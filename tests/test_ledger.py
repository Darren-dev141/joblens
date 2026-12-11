import json
import os
import tempfile
import unittest

from joblens import ledger as LG


def mk():
    d = tempfile.mkdtemp()
    return LG.Ledger(os.path.join(d, "jobs.db")), d


class CanonicalTests(unittest.TestCase):
    def test_variants_collapse(self):
        a = LG.canonical_url("https://www.Acme.test/jobs/1/?utm_source=x&gh_src=y#apply")
        b = LG.canonical_url("HTTPS://acme.test/jobs/1/")
        self.assertEqual(a, b)
        self.assertEqual(a, "https://acme.test/jobs/1")
        self.assertEqual(LG.canonical_url("http://acme.test/jobs/1"), "http://acme.test/jobs/1")  # scheme kept

    def test_real_query_params_kept_and_sorted(self):
        self.assertEqual(LG.canonical_url("https://a.test/j?id=7&b=1"), LG.canonical_url("https://a.test/j?b=1&id=7"))
        self.assertIn("id=7", LG.canonical_url("https://a.test/j?id=7&utm_medium=z"))

    def test_employer_from_ats_url(self):
        self.assertEqual(LG.employer_from_url("https://boards.greenhouse.io/acme/jobs/1"), "acme")
        self.assertEqual(LG.employer_from_url("https://globex.wd5.myworkdayjobs.com/en/x"), "globex")
        self.assertIsNone(LG.employer_from_url("https://acme.test/careers/1"))

    def test_dedupe_key_needs_employer_and_title(self):
        self.assertIsNone(LG.dedupe_key(None, "Engineer", "X"))
        self.assertEqual(LG.dedupe_key("Acme, Inc.", "Data  Engineer", "NYC"), LG.dedupe_key("acme inc", "data engineer", "nyc"))


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.l, self.dir = mk()
        self.addCleanup(self.l.close)

    def test_schema_tables_and_columns(self):
        names = {r[0] for r in self.l.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"postings", "applications", "lanes", "runs"} <= names)
        cols = {r[1] for r in self.l.db.execute("PRAGMA table_info(postings)")}
        for c in ("canonical_url", "employer", "title", "location", "work_mode", "ats_type", "status",
                  "coverage_score", "source", "first_seen_at", "last_verified_at", "raw_json"):
            self.assertIn(c, cols)

    def test_upsert_is_idempotent_and_none_never_overwrites(self):
        i, created = self.l.upsert_posting("https://a.test/j/1?utm_source=z", employer="Acme", title="Engineer",
                                           status="LIVE", verified=True, now="2026-01-01T00:00:00Z")
        j, created2 = self.l.upsert_posting("https://a.test/j/1", status="CLOSED", now="2026-01-02T00:00:00Z")
        self.assertEqual((i, created, j, created2), (i, True, i, False))
        p = self.l.get_posting(i)
        self.assertEqual(p["employer"], "Acme")        # kept
        self.assertEqual(p["status"], "CLOSED")        # updated
        self.assertEqual(p["first_seen_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(p["last_verified_at"], "2026-01-01T00:00:00Z")  # not verified in 2nd call
        self.assertEqual(self.l.db.execute("SELECT COUNT(*) FROM postings").fetchone()[0], 1)

    def test_get_by_id_or_url(self):
        i, _ = self.l.upsert_posting("https://a.test/j/9", title="T")
        self.assertEqual(self.l.get_posting(str(i))["id"], i)
        self.assertEqual(self.l.get_posting("https://www.a.test/j/9/")["id"], i)
        self.assertIsNone(self.l.get_posting(999))

    def test_application_marks_handled_and_plan_does_not(self):
        i, _ = self.l.upsert_posting("https://a.test/j/1", status="LIVE")
        self.assertFalse(self.l.is_handled(i))
        self.l.record_application(i, lane="alpha", status="planned")
        self.assertFalse(self.l.is_handled(i))
        self.l.record_application(i, lane="alpha", status="APPLIED", confirmation_id="C-1")
        self.assertTrue(self.l.is_handled(i))
        self.assertTrue(self.l.is_handled(i, "alpha"))
        self.assertFalse(self.l.is_handled(i, "beta"))   # other lane's profile may still apply
        self.assertEqual(len(self.l.applications_for(i)), 1)  # upsert, not duplicate row
        self.assertEqual(self.l.applications_for(i)[0]["confirmation_id"], "C-1")

    def test_laneless_application_counts_for_every_lane(self):
        i, _ = self.l.upsert_posting("https://a.test/j/1", status="LIVE")
        self.l.record_application(i, status="APPLIED")
        self.assertTrue(self.l.is_handled(i, "beta"))

    def test_bad_application_status_and_missing_posting(self):
        i, _ = self.l.upsert_posting("https://a.test/j/1")
        with self.assertRaises(ValueError):
            self.l.record_application(i, status="MAYBE")
        with self.assertRaises(KeyError):
            self.l.record_application(404, status="APPLIED")

    def test_lanes_roundtrip(self):
        self.l.upsert_lane("data", description="d", filters={"include_keywords": ["data"]})
        self.l.upsert_lane("data", filters={"include_keywords": ["data", "analytics"]})
        lane = self.l.get_lane("data")
        self.assertEqual(lane["description"], "d")
        self.assertEqual(lane["filters"]["include_keywords"], ["data", "analytics"])
        with self.assertRaises(ValueError):
            self.l.upsert_lane("  ")

    def test_active_excludes_applied_hardstop_and_not_live(self):
        a, _ = self.l.upsert_posting("https://a.test/1", title="A", status="LIVE", coverage_score=40)
        b, _ = self.l.upsert_posting("https://a.test/2", title="B", status="LIVE", coverage_score=90)
        c, _ = self.l.upsert_posting("https://a.test/3", title="C", status="LIVE", preflight_verdict="HARD_STOP")
        d, _ = self.l.upsert_posting("https://a.test/4", title="D", status="CLOSED")
        e, _ = self.l.upsert_posting("https://a.test/5", title="E", status="LIVE", coverage_score=99)
        self.l.record_application(e, status="CONFIRMED")
        self.assertEqual([p["id"] for p in self.l.active()], [b, a])  # best coverage first

    def test_lane_filters_applied_to_active(self):
        self.l.upsert_posting("https://a.test/1", title="Data Engineer", status="LIVE", work_mode="remote")
        self.l.upsert_posting("https://a.test/2", title="Sales Lead", status="LIVE", work_mode="onsite")
        self.l.upsert_lane("data", filters={"include_keywords": ["data"], "work_modes": ["remote", "hybrid"]})
        self.assertEqual([p["title"] for p in self.l.active("data")], ["Data Engineer"])
        self.assertEqual(len(self.l.active()), 2)

    def test_runs(self):
        r = self.l.start_run("ingest", "x", {"q": 1})
        self.assertIsNone(self.l.last_run("ingest"))
        self.l.finish_run(r, {"new": 2}, receipt_head="abc")
        self.assertEqual(json.loads(self.l.last_run("ingest")["counts_json"]), {"new": 2})


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.l, self.dir = mk()
        self.addCleanup(self.l.close)
        self.a, _ = self.l.upsert_posting("https://a.test/1", title="Engineer <b>", employer="Acme", status="LIVE",
                                          coverage_score=80, verified=True, now="2026-02-01T00:00:00Z",
                                          raw={"receipt_hash": "h1", "live_reason": "ok"})
        self.b, _ = self.l.upsert_posting("https://a.test/2", title="Applied Role", employer="Globex", status="LIVE")
        self.l.record_application(self.b, status="APPLIED")

    def test_feed_is_derived_and_excludes_applied(self):
        out = os.path.join(self.dir, "out", "feed.json")
        data = self.l.export_feed(out)
        with open(out, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("<b>", raw)  # escaped like the dashboard feed
        on_disk = json.loads(raw)
        self.assertTrue(on_disk["derived_export"])
        self.assertEqual(on_disk["source_of_truth"], "jobs.db")
        self.assertEqual([r["title"] for r in on_disk["records"]], ["Engineer <b>"])
        self.assertEqual(on_disk["records"][0]["receipt_hash"], "h1")
        self.assertEqual(data["metrics"]["total"], 1)

    def test_editing_export_changes_nothing_in_ledger(self):
        out = os.path.join(self.dir, "feed.json")
        self.l.export_feed(out)
        with open(out, "w") as f:
            f.write("{}")
        self.assertEqual(len(self.l.active()), 1)  # record unaffected

    def test_digest_never_reserves_applied_role(self):
        text, items = self.l.export_digest(os.path.join(self.dir, "d.md"))
        self.assertIn("Engineer", text)
        self.assertNotIn("Applied Role", text)
        self.assertEqual(len(items), 1)

    def test_digest_new_only_uses_last_digest_run(self):
        _, first = self.l.export_digest(new_only=True, now="2026-03-01T00:00:00Z")
        self.assertEqual(len(first), 1)
        _, second = self.l.export_digest(new_only=True, now="2026-03-02T00:00:00Z")
        self.assertEqual(len(second), 0)
        self.l.upsert_posting("https://a.test/3", title="Fresh", status="LIVE", now="2026-03-02T12:00:00Z")
        _, third = self.l.export_digest(new_only=True, now="2026-03-03T00:00:00Z")
        self.assertEqual([p["title"] for p in third], ["Fresh"])

    def test_summary(self):
        s = self.l.summary()
        self.assertEqual(s["postings"], 2)
        self.assertEqual(s["applications"], {"APPLIED": 1})
        self.assertEqual(s["active_count"], 1)


if __name__ == "__main__":
    unittest.main()
