import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from joblens import cli, ledger as LG, liveness as L, mcp_server as M, pipeline, preflight, receipts

PAD = "<p>" + "Acme Example builds friendly tools for analysts everywhere. " * 6 + "</p>"


def page(title, reqs, extra="", loc="Location: Remote"):
    lis = "".join(f"<li>{r}</li>" for r in reqs)
    return (f"<html><title>{title}</title><body><h1>{title}</h1>{PAD}<p>{loc}</p>{extra}"
            f"<h2>Requirements</h2><ul>{lis}</ul><h2>Benefits</h2><ul><li>Snacks</li></ul></body></html>")


PAGES = {
    "https://boards.greenhouse.io/acme/jobs/1": page("Data Engineer", ["Proficiency in Python and SQL", "Experience with Docker"]),
    "https://jobs.lever.co/globex/2": page("Platform Engineer", ["Kubernetes"], extra="<p>Active TS/SCI clearance required.</p>"),
    "https://boards.greenhouse.io/initech/jobs/3": page("Analyst", ["SQL"]),
    "https://boards.greenhouse.io/acme/jobs/5": page("Data Engineer", ["Python"]),   # same role, other URL
}
PROFILE = {"skills": ["python", "sql"], "tools": ["docker"], "years_experience": 3}


class FakeFetcher:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def fetch(self, url):
        base = LG.canonical_url(url)
        self.calls.append(base)
        for k, v in self.pages.items():
            if LG.canonical_url(k) == base:
                return L.FetchResult(200, url, v)
        return L.FetchResult(404, url, "")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.led = LG.Ledger(os.path.join(self.dir, "jobs.db"))
        self.addCleanup(self.led.close)
        self.log = receipts.ReceiptLog(os.path.join(self.dir, "r.jsonl"))
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        self.fetcher = FakeFetcher(PAGES)


class IngestTests(Base):
    def run_ingest(self, urls, **kw):
        cands = pipeline.collect_candidates(urls=urls)
        return pipeline.ingest(self.led, cands, profile=PROFILE, fetcher=self.fetcher, receipts=self.log, **kw)

    def test_end_to_end(self):
        # Role 3 was applied to earlier: the ledger (not a side "seen list") must stop it being served again.
        pid, _ = self.led.upsert_posting("https://boards.greenhouse.io/initech/jobs/3", employer="initech", title="Analyst", status="LIVE")
        self.led.record_application(pid, status="CONFIRMED", confirmation_id="X-1")
        urls = list(PAGES) + ["https://boards.greenhouse.io/acme/jobs/1?utm_source=newsletter",
                              "https://boards.greenhouse.io/acme/jobs/404"]
        res = self.run_ingest(urls)
        c = res["counts"]
        self.assertEqual(c["already_applied"], 1)
        self.assertNotIn("https://boards.greenhouse.io/initech/jobs/3", self.fetcher.calls)   # skipped before any fetch
        self.assertEqual(c["duplicate_in_run"], 1)       # tracking-param variant
        self.assertEqual(c["new"], 2)                      # acme/1 and globex/2 (acme/5 is the same role)
        self.assertEqual(c["duplicate"], 1)                # acme/5 == acme/1 by employer+title+location
        self.assertEqual(c["not_live"], 1)
        self.assertEqual(c["preflight_hard_stop"], 1)
        self.assertEqual(c["preflight_pass"], 1)

        good = self.led.get_posting("https://boards.greenhouse.io/acme/jobs/1")
        self.assertEqual((good["status"], good["ats_type"], good["work_mode"], good["employer"]),
                         ("LIVE", "greenhouse", "remote", "acme"))
        self.assertEqual(good["preflight_verdict"], "PASS")
        self.assertEqual(good["coverage_score"], 100.0)
        self.assertEqual(good["raw"]["route"], "browser_wave")
        self.assertTrue(good["raw"]["receipt_hash"] and good["raw"]["preflight_receipt_hash"])
        bad = self.led.get_posting("https://jobs.lever.co/globex/2")
        self.assertEqual(bad["preflight_verdict"], "HARD_STOP")
        self.assertEqual(self.led.get_posting("https://boards.greenhouse.io/acme/jobs/404")["status"], "NOT_FOUND")

        # Active set: only the passing posting. Applied, hard-stopped, closed, duplicate are all out.
        self.assertEqual([p["canonical_url"] for p in self.led.active()], ["https://boards.greenhouse.io/acme/jobs/1"])
        text, items = self.led.export_digest()
        self.assertIn("Data Engineer", text)
        self.assertNotIn("Analyst", text)
        self.assertNotIn("Platform Engineer", text)

        # Receipts: gate + preflight receipts, chain intact, run recorded with chain head.
        ok, n, errs = receipts.verify_file(self.log.path)
        self.assertTrue(ok, errs)
        self.assertEqual(n, 4 + 2)   # gate: acme/1, globex/2, acme/5 (dup found post-fetch), acme/404; preflight: acme/1, globex/2
        run = self.led.last_run("ingest")
        self.assertEqual(run["receipt_head"], res["receipt_head"])

    def test_second_run_updates_not_duplicates(self):
        self.run_ingest(["https://boards.greenhouse.io/acme/jobs/1"])
        res = self.run_ingest(["https://boards.greenhouse.io/acme/jobs/1"])
        self.assertEqual(res["counts"].get("new", 0), 0)
        self.assertEqual(res["counts"]["updated"], 1)
        self.assertEqual(self.led.db.execute("SELECT COUNT(*) FROM postings").fetchone()[0], 1)

    def test_applying_after_ingest_removes_from_next_digest(self):
        self.run_ingest(["https://boards.greenhouse.io/acme/jobs/1"])
        self.assertEqual(len(self.led.active()), 1)
        p = self.led.get_posting("https://boards.greenhouse.io/acme/jobs/1")
        self.led.record_application(p["id"], status="APPLIED")
        res = self.run_ingest(["https://boards.greenhouse.io/acme/jobs/1"])
        self.assertEqual(res["counts"]["already_applied"], 1)
        self.assertEqual(self.led.active(), [])

    def test_lane_scoped_dedup(self):
        self.led.upsert_lane("alpha", filters={})
        self.led.upsert_lane("beta", filters={})
        self.run_ingest(["https://boards.greenhouse.io/acme/jobs/1"], lane="alpha")
        p = self.led.get_posting("https://boards.greenhouse.io/acme/jobs/1")
        self.led.record_application(p["id"], lane="alpha", status="APPLIED")
        self.assertEqual(self.run_ingest([p["canonical_url"]], lane="alpha")["counts"]["already_applied"], 1)
        self.assertEqual(self.run_ingest([p["canonical_url"]], lane="beta")["counts"]["updated"], 1)

    def test_lane_policy_changes_verdict(self):
        self.led.upsert_lane("strict", filters={"policy": {"max_min_years_experience": 1}})
        url = "https://boards.greenhouse.io/acme/jobs/9"
        self.fetcher.pages[url] = page("Senior Engineer", ["Python", "3+ years of experience with Python"])
        res = self.run_ingest([url], lane="strict")
        self.assertEqual(res["counts"]["preflight_hard_stop"], 1)
        self.assertIn("min_years_experience", {r["rule"] for r in self.led.get_posting(url)["raw"]["preflight_reasons"]})

    def test_file_source_and_missing_firecrawl(self):
        path = os.path.join(self.dir, "src.json")
        with open(path, "w") as f:
            json.dump({"postings": [{"url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Data Engineer", "employer": "Acme"}]}, f)
        cands = pipeline.collect_candidates(files=[path])
        self.assertEqual(cands[0]["employer"], "Acme")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                pipeline.collect_candidates(queries=["x"])

    def test_query_source_uses_firecrawl_client(self):
        client = mock.Mock(configured=True, base_url="http://fc.test")
        client.search.return_value = [{"url": "https://boards.greenhouse.io/acme/jobs/1", "title": "Data Engineer"}]
        cands = pipeline.collect_candidates(queries=["q"], client=client, limit=3)
        client.search.assert_called_once_with("q", limit=3)
        self.assertEqual((cands[0]["source"], cands[0]["query"]), ("firecrawl:http://fc.test", "q"))


class TargetTests(Base):
    def setUp(self):
        super().setUp()
        pipeline.ingest(self.led, pipeline.collect_candidates(urls=["https://boards.greenhouse.io/acme/jobs/1"]),
                        fetcher=self.fetcher, receipts=self.log)  # no profile -> unscored
        self.pid = self.led.get_posting("https://boards.greenhouse.io/acme/jobs/1")["id"]

    def test_unscored_without_profile_then_score(self):
        self.assertIsNone(self.led.get_posting(self.pid)["coverage_score"])
        res = pipeline.score_target(self.led, str(self.pid), PROFILE)
        self.assertEqual(res["score"], 100.0)
        self.assertEqual(self.led.get_posting(self.pid)["coverage_score"], 100.0)

    def test_score_unknown_posting(self):
        with self.assertRaises(KeyError):
            pipeline.score_target(self.led, 999, PROFILE)

    def test_preflight_by_id_uses_stored_text_without_fetch(self):
        n = len(self.fetcher.calls)
        res = pipeline.preflight_target(self.led, self.pid, receipts=self.log,
                                        policy=preflight.load_policy(None, allowed_work_modes=["onsite"]))
        self.assertEqual(res["verdict"], "HARD_STOP")
        self.assertEqual(len(self.fetcher.calls), n)
        self.assertEqual(self.led.get_posting(self.pid)["preflight_verdict"], "HARD_STOP")
        self.assertTrue(res["receipt_hash"])

    def test_preflight_by_live_url_not_in_ledger(self):
        res = pipeline.preflight_target(self.led, "https://jobs.lever.co/globex/2", fetcher=self.fetcher)
        self.assertEqual(res["verdict"], "HARD_STOP")
        self.assertIsNone(res["posting_id"])

    def test_preflight_dead_url_refuses(self):
        with self.assertRaises(RuntimeError):
            pipeline.preflight_target(self.led, "https://boards.greenhouse.io/acme/jobs/404", fetcher=self.fetcher)

    def test_preflight_unknown_id(self):
        with self.assertRaises(KeyError):
            pipeline.preflight_target(self.led, 12345)


class InitTests(unittest.TestCase):
    def test_init_creates_generic_workspace_and_is_idempotent(self):
        d = tempfile.mkdtemp()
        r = pipeline.init_workspace(d)
        self.assertEqual(len(r["created"]), 3)
        self.assertEqual(pipeline.init_workspace(d)["created"], [])
        cfg = pipeline.load_config(os.path.join(d, "joblens.json"))
        self.assertEqual(cfg["lanes"][0]["name"], "example")
        led = LG.Ledger(os.path.join(d, "jobs.db"))
        self.assertEqual([l["name"] for l in led.list_lanes()], ["example"])
        led.close()
        self.assertEqual(preflight.load_policy(cfg["policy"])["block_clearance"], True)


class CliTests(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", self.led.path, "--receipts", self.log.path, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_full_cli_flow(self):
        prof = os.path.join(self.dir, "profile.json")
        with open(prof, "w") as f:
            json.dump(PROFILE, f)
        with mock.patch.object(pipeline, "make_fetcher", return_value=(self.fetcher, mock.Mock(configured=False))):
            code, out, _ = self.run_cli("ingest", "--url", "https://boards.greenhouse.io/acme/jobs/1",
                                        "--url", "https://jobs.lever.co/globex/2", "--profile", prof)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["counts"]["new"], 2)
            code, out, _ = self.run_cli("preflight", "2")
            self.assertEqual((code, json.loads(out)["verdict"]), (5, "HARD_STOP"))
            code, out, _ = self.run_cli("preflight", "1")
            self.assertEqual((code, json.loads(out)["verdict"]), (0, "PASS"))
        code, out, _ = self.run_cli("score", "1", "--profile", prof)
        self.assertEqual(json.loads(out)["score"], 100.0)
        code, out, _ = self.run_cli("status")
        status = json.loads(out)
        self.assertEqual((status["postings"], status["active_count"]), (2, 1))
        code, out, _ = self.run_cli("applied", "1", "--lane", "x", "--confirmation", "C-9")
        self.assertEqual(json.loads(out)["applications"][0]["status"], "APPLIED")
        code, out, _ = self.run_cli("status")
        self.assertEqual(json.loads(out)["active_count"], 0)
        feed = os.path.join(self.dir, "feed.json")
        code, out, _ = self.run_cli("export-feed", "--out", feed)
        self.assertEqual(json.loads(out)["records"], 0)
        code, out, _ = self.run_cli("export-digest")
        self.assertIn("0 verified-live", out)
        code, out, _ = self.run_cli("verify-receipts")
        self.assertEqual(code, 0)

    def test_lane_commands_and_unknown_lane(self):
        code, out, _ = self.run_cli("lane", "add", "alpha", "--filters-json", '{"work_modes":["remote"]}')
        self.assertEqual(json.loads(out)[0]["filters"]["work_modes"], ["remote"])
        code, _, err = self.run_cli("ingest", "--lane", "nope", "--url", "https://a.test/j")
        self.assertEqual(code, 3)
        self.assertIn("unknown lane", err)

    def test_ingest_without_sources_is_an_error(self):
        code, _, err = self.run_cli("ingest")
        self.assertEqual(code, 3)
        self.assertIn("no sources", err)

    def test_applied_unknown_target(self):
        code, _, err = self.run_cli("applied", "https://a.test/never-ingested")
        self.assertEqual(code, 3)

    def test_init_cli(self):
        d = tempfile.mkdtemp()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["init", d]), 0)
        self.assertTrue(os.path.exists(os.path.join(d, "jobs.db")))


class McpUnifiedTests(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"JOBLENS_RECEIPTS": self.log.path, "JOBLENS_DB": self.led.path})
        env.start()
        self.addCleanup(env.stop)

    def call(self, name, args, **kw):
        r = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, **kw)
        return r["result"]["isError"], json.loads(r["result"]["content"][0]["text"]) if not r["result"]["isError"] else r["result"]["content"][0]["text"]

    def test_unified_tools_round_trip(self):
        err, res = self.call("joblens_ingest_and_verify",
                             {"urls": ["https://boards.greenhouse.io/acme/jobs/1", "https://jobs.lever.co/globex/2"],
                              "profile": PROFILE}, fetcher=self.fetcher)
        self.assertFalse(err)
        self.assertEqual(res["counts"]["new"], 2)
        err, st = self.call("joblens_ledger_status", {})
        self.assertEqual((st["postings"], st["active_count"]), (2, 1))
        err, pf = self.call("joblens_preflight", {"target": "2"}, fetcher=self.fetcher)
        self.assertEqual(pf["verdict"], "HARD_STOP")
        err, sc = self.call("joblens_score", {"posting_id": "1", "profile": PROFILE})
        self.assertEqual(sc["score"], 100.0)
        err, v = self.call("joblens_verify_receipts", {})
        self.assertTrue(v["ok"])

    def test_ingest_without_sources_reports_error(self):
        err, msg = self.call("joblens_ingest_and_verify", {}, fetcher=self.fetcher)
        self.assertTrue(err)
        self.assertIn("no sources", msg)

    def test_preflight_missing_target_is_invalid_params(self):
        r = M.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "joblens_preflight", "arguments": {}}})
        self.assertEqual(r["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
