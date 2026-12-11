"""v2.2.0: concurrent fetching, discovery index (Greenhouse / Lever / Ashby, FTS5, ETag 304), tailor and
prep-apply gates. Offline: every payload is mocked; synthetic companies and a dummy profile only."""
import io
import warnings
import json
import os
import random
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from joblens import cli, concurrency, discover, ledger as LG, liveness as L, mcp_server, pipeline, receipts, tailor

warnings.simplefilter("ignore", ResourceWarning)
NOW = "2026-12-11T12:00:00Z"
PAGE = ("<html><head><title>{t}</title></head><body><h1>{t}</h1>"
        "<p>Acme Corp builds friendly analytics tools and data pipelines for teams everywhere around the world.</p>"
        "<h2>Requirements</h2><ul><li>3+ years of experience with Python and SQL</li><li>Experience with Docker</li>"
        "<li>Experience with Kubernetes</li></ul><h2>Nice to have</h2><ul><li>Experience with Airflow</li></ul>"
        "<p>We offer good benefits and a supportive team. " + "More details about the role. " * 20 + "</p></body></html>")
DUMMY_PROFILE = {"name": "Test Person", "email": "test.person@example.com", "phone": "555-010-0000",
                 "location": "Springfield, USA", "links": {"linkedin": "https://www.linkedin.com/in/example",
                                                          "github": "https://github.com/example"},
                 "work_authorization": "Authorized to work in the US", "requires_sponsorship": False,
                 "skills": ["python", "sql"], "tools": ["docker"], "years_experience": 4,
                 "answers": {"relocation": "Open to discussing"},
                 "projects": [{"name": "Pipeline", "bullets": ["Built Python and SQL data pipelines on Docker"]}],
                 "experience": [{"title": "Analyst", "bullets": ["Wrote SQL reports for a sales team"]}]}


class SlowFetcher:
    """Thread-safe fake: random latency, LIVE pages unless the path contains 'dead' (404)."""

    def __init__(self, seed=0):
        self.lock, self.calls, self.rng = threading.Lock(), [], random.Random(seed)
        self.inflight, self.max_inflight = {}, {}

    def fetch(self, url):
        host = url.split("/")[2]
        with self.lock:
            self.calls.append(url)
            self.inflight[host] = self.inflight.get(host, 0) + 1
            self.max_inflight[host] = max(self.max_inflight.get(host, 0), self.inflight[host])
            delay = self.rng.random() * 0.02
        time.sleep(delay)
        with self.lock:
            self.inflight[host] -= 1
        if "dead" in url:
            return L.FetchResult(404, url, "not found")
        n = url.rstrip("/").rsplit("/", 1)[-1]
        return L.FetchResult(200, url, PAGE.format(t=f"Data Engineer {n}"))


def urls(n=24):
    out = []
    for i in range(n):
        host = ("job-boards.greenhouse.io/acme/jobs", "jobs.lever.co/acme", "careers.example.org/jobs")[i % 3]
        out.append(f"https://{host}/{'dead' if i % 5 == 0 else ''}{1000 + i}")
    return out


class _NoSSRF(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        self.dir = tempfile.mkdtemp()


class ConcurrencyTests(_NoSSRF):
    def test_single_flight_fetches_once_and_never_caches_failures(self):
        cache, calls = concurrency.SingleFlightCache(), []

        def fn():
            calls.append(1)
            time.sleep(0.02)
            return "ok"
        threads = [threading.Thread(target=lambda: cache.get_or_fetch("k", fn)) for _ in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(calls), 1)
        self.assertEqual(cache.get_or_fetch("bad", lambda: "fail", keep=lambda r: False), "fail")
        self.assertNotIn("bad", cache)
        self.assertEqual(cache.get_or_fetch("bad", lambda: "second", keep=lambda r: False), "second")

    def test_classify_many_keeps_input_order_and_fetches_duplicates_once(self):
        f = SlowFetcher()
        us = urls(12) + [urls(12)[1]]
        vs = concurrency.classify_many(us, fetcher=f, workers=8, per_host=3)
        self.assertEqual([v.url for v in vs], us)
        self.assertEqual(len(f.calls), 12)
        self.assertEqual([v.status for v in vs], [L.classify(u, fetcher=SlowFetcher()).status for u in us])

    def test_per_host_cap_is_respected(self):
        f = SlowFetcher()
        concurrency.classify_many(urls(30), fetcher=f, workers=16, per_host=2)
        self.assertLessEqual(max(f.max_inflight.values()), 2)

    def _ingest(self, workers, tag):
        led = LG.Ledger(os.path.join(self.dir, f"{tag}.db"))
        self.addCleanup(led.close)
        log = receipts.ReceiptLog(os.path.join(self.dir, f"{tag}.jsonl"))
        us = urls(24)
        cands = pipeline.collect_candidates(urls=us + [us[2] + "?utm_source=x"])
        res = pipeline.ingest(led, cands, fetcher=SlowFetcher(seed=workers), receipts=log, now=NOW, workers=workers,
                              profile={"skills": ["python", "sql"], "tools": ["docker"], "years_experience": 4})
        rows = [(p["canonical_url"], p["status"], p["preflight_verdict"], p["coverage_score"])
                for p in led.db.execute("SELECT * FROM postings ORDER BY id")]
        return res, rows, log.path

    def test_concurrent_ingest_is_identical_to_sequential(self):
        r1, rows1, p1 = self._ingest(1, "seq")
        r8, rows8, p8 = self._ingest(8, "par")
        self.assertEqual(r1["counts"], r8["counts"])
        self.assertEqual(rows1, rows8)
        with open(p1) as a, open(p8) as b:
            self.assertEqual(a.read(), b.read())  # same receipts, same order, same hash chain
        ok, n, errs = receipts.verify_file(p8)
        self.assertTrue(ok, errs)
        self.assertEqual(r8["counts"].get("duplicate_in_run"), 1)

    def test_concurrent_receipt_chain_detects_tampering(self):
        _, _, path = self._ingest(8, "tamper")
        lines = open(path).read().splitlines()
        rec = json.loads(lines[3])
        rec["status"] = "LIVE" if rec["status"] != "LIVE" else "CLOSED"
        lines[3] = json.dumps(rec)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        self.assertFalse(receipts.verify_file(path)[0])
        _, _, path2 = self._ingest(8, "drop")
        lines = open(path2).read().splitlines()
        del lines[2]
        with open(path2, "w") as f:
            f.write("\n".join(lines) + "\n")
        self.assertFalse(receipts.verify_file(path2)[0])

    def test_applied_postings_are_not_prefetched(self):
        led = LG.Ledger(os.path.join(self.dir, "ap.db"))
        self.addCleanup(led.close)
        log = receipts.ReceiptLog(os.path.join(self.dir, "ap.jsonl"))
        us = urls(6)
        pipeline.ingest(led, pipeline.collect_candidates(urls=us), fetcher=SlowFetcher(), receipts=log, workers=4)
        led.record_application(led.get_posting(us[1])["id"], status="APPLIED")
        f = SlowFetcher()
        res = pipeline.ingest(led, pipeline.collect_candidates(urls=us), fetcher=f, receipts=log, workers=4)
        self.assertNotIn(us[1], f.calls)
        self.assertEqual(res["counts"].get("already_applied"), 1)

    def test_ashby_board_downloaded_once_under_concurrency(self):
        from tests.test_v212_ashby import FakeFetcher, board, job
        jobs = [job(id=f"0000000{i}-2222-3333-4444-555555555555",
                    jobUrl=f"https://jobs.ashbyhq.com/acme/0000000{i}-2222-3333-4444-555555555555") for i in range(6)]
        f = FakeFetcher(api=board(*jobs))
        vs = concurrency.classify_many([j["jobUrl"] for j in jobs], fetcher=f, workers=6)
        self.assertTrue(all(v.live for v in vs))
        self.assertEqual(sum(1 for c in f.calls if c.startswith("https://api.ashbyhq.com/")), 1)

    def test_cli_check_concurrent_output_in_input_order(self):
        us = urls(9)
        out = io.StringIO()
        with mock.patch.object(pipeline, "make_fetcher", return_value=(SlowFetcher(), None)), redirect_stdout(out):
            rc = cli.main(["check", *us, "--workers", "6", "--receipts", os.path.join(self.dir, "c.jsonl")])
        lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([x["url"] for x in lines], us)
        self.assertEqual(rc, 2)
        self.assertTrue(receipts.verify_file(os.path.join(self.dir, "c.jsonl"))[0])


GH = {"jobs": [{"id": 1, "title": "Data Engineer", "location": {"name": "Remote, US"}, "company_name": "Acme",
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1", "updated_at": "2026-12-01T00:00:00-05:00",
                "content": "&lt;p&gt;Build &lt;b&gt;Python&lt;/b&gt; pipelines&lt;/p&gt;"},
               {"id": 2, "title": "Product Designer", "location": {"name": "New York, NY"},
                "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/2", "updated_at": "2026-12-02T00:00:00Z"}]}
LV = [{"id": "aaa", "text": "Machine Learning Engineer", "categories": {"location": "Toronto"},
       "hostedUrl": "https://jobs.lever.co/beta/aaa", "createdAt": 1765000000000, "descriptionPlain": "Train models in PyTorch."}]
AB = {"apiVersion": "1", "jobs": [{"id": "x1", "title": "Data Engineer", "location": "Remote, US", "isListed": True,
                                   "jobUrl": "https://jobs.ashbyhq.com/acme/x1", "descriptionPlain": "Python, SQL",
                                   "publishedAt": "2026-12-03T00:00:00Z"},
                                  {"id": "x2", "title": "Hidden", "location": "", "isListed": False,
                                   "jobUrl": "https://jobs.ashbyhq.com/acme/x2"}]}


class FakeBoards:
    """Public board APIs with ETags; `honor_etag=False` simulates a server that ignores If-None-Match."""

    def __init__(self, payloads, honor_etag=True):
        self.payloads, self.honor, self.calls, self.lock = payloads, honor_etag, [], threading.Lock()

    def __call__(self, url, headers):
        with self.lock:
            self.calls.append((url, dict(headers)))
        for key, body in self.payloads.items():
            if key in url:
                raw = json.dumps(body).encode()
                etag = 'W/"%d"' % (hash(raw) & 0xFFFFFF)
                if self.honor and headers.get("If-None-Match") == etag:
                    return {"status": 304, "headers": {"etag": etag}, "body": b"", "error": None}
                return {"status": 200, "headers": {"etag": etag}, "body": raw, "error": None}
        return {"status": 404, "headers": {}, "body": b"", "error": "HTTP 404"}


BOARDS = [{"ats": "greenhouse", "slug": "acme", "company": "Acme"}, {"ats": "lever", "slug": "beta", "company": "Beta"},
          {"ats": "ashby", "slug": "acme", "company": "Acme"}, {"ats": "greenhouse", "slug": "gone", "company": None}]


class DiscoverTests(_NoSSRF):
    def setUp(self):
        super().setUp()
        self.ix = discover.Index(os.path.join(self.dir, "d.db"))
        self.addCleanup(self.ix.close)
        self.payloads = {"greenhouse.io/v1/boards/acme/": GH, "lever.co/v0/postings/beta": LV, "job-board/acme": AB}

    def test_parse_each_ats(self):
        gh = discover.parse_board("greenhouse", "acme", GH)
        self.assertEqual([r["title"] for r in gh], ["Data Engineer", "Product Designer"])
        self.assertEqual(gh[0]["employer"], "Acme")
        self.assertEqual(gh[0]["snippet"], "Build Python pipelines")
        lv = discover.parse_board("lever", "beta", LV, "Beta")
        self.assertEqual((lv[0]["location"], lv[0]["employer"]), ("Toronto", "Beta"))
        self.assertTrue(lv[0]["updated_at"].startswith("2025-12-06"))
        ab = discover.parse_board("ashby", "acme", AB)
        self.assertEqual([r["job_id"] for r in ab], ["x1"])  # unlisted dropped

    def test_api_urls(self):
        self.assertEqual(discover.api_url("greenhouse", "acme"), "https://boards-api.greenhouse.io/v1/boards/acme/jobs")
        self.assertEqual(discover.api_url("lever", "beta"), "https://api.lever.co/v0/postings/beta?mode=json")
        self.assertEqual(discover.api_url("ashby", "acme"), "https://api.ashbyhq.com/posting-api/job-board/acme")

    def test_cold_then_warm_sync_uses_304(self):
        get = FakeBoards(self.payloads)
        cold = discover.sync(self.ix, BOARDS, get=get, workers=4)
        self.assertEqual(cold["outcomes"], {"updated": 3, "error": 1})
        self.assertEqual(self.ix.stats()["roles_active"], 4)
        warm = discover.sync(self.ix, BOARDS, get=get, workers=4)
        self.assertEqual(warm["outcomes"], {"not_modified": 3, "error": 1})
        self.assertEqual(warm["roles_written"], 0)
        sent = [h for u, h in get.calls[4:] if "gone" not in u]
        self.assertTrue(all("If-None-Match" in h for h in sent))
        self.assertEqual(self.ix.stats()["roles_active"], 4)
        self.assertEqual(self.ix.board_state("greenhouse", "acme")["job_count"], 2)

    def test_server_ignoring_etag_is_skipped_by_body_hash(self):
        get = FakeBoards(self.payloads, honor_etag=False)
        discover.sync(self.ix, BOARDS[:3], get=get)
        self.assertEqual(discover.sync(self.ix, BOARDS[:3], get=get)["outcomes"], {"unchanged_hash": 3})

    def test_force_redownloads_and_removed_roles_go_inactive(self):
        get = FakeBoards(self.payloads)
        discover.sync(self.ix, BOARDS[:1], get=get)
        self.payloads["greenhouse.io/v1/boards/acme/"] = {"jobs": GH["jobs"][:1]}
        res = discover.sync(self.ix, BOARDS[:1], get=get)
        self.assertEqual(res["outcomes"], {"updated": 1})
        self.assertEqual(discover.search(self.ix, "designer")["hits"], [])
        self.assertEqual(discover.sync(self.ix, BOARDS[:1], get=get, force=True)["outcomes"], {"updated": 1})
        self.assertNotIn("If-None-Match", get.calls[-1][1])

    def test_fts_search_ranks_dedups_and_skips_applied(self):
        discover.sync(self.ix, BOARDS, get=FakeBoards(self.payloads))
        res = discover.search(self.ix, "data engineer")
        self.assertEqual(len(res["hits"]), 1)  # Greenhouse + Ashby copies of the same Acme role
        self.assertEqual(res["deduped"], 1)
        self.assertLess(res["fts_ms"], 50)
        self.assertEqual(discover.search(self.ix, "pytorch")["hits"][0]["employer"], "Beta")
        self.assertEqual(discover.search(self.ix, "toron")["hits"][0]["title"], "Machine Learning Engineer")  # prefix
        led = LG.Ledger(os.path.join(self.dir, "j.db"))
        self.addCleanup(led.close)
        pid, _ = led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/1", employer="Acme",
                                    title="Data Engineer", location="Remote, US", status="LIVE")
        led.record_application(pid, status="APPLIED")
        res = discover.search(self.ix, "data engineer", led=led)
        self.assertEqual((res["hits"], res["excluded_already_applied"]), ([], 1))
        self.assertEqual(len(discover.search(self.ix, "data engineer", led=led, include_handled=True)["hits"]), 1)
        self.assertEqual(discover.search(self.ix, "engineer", ats="lever")["hits"][0]["ats"], "lever")
        with self.assertRaises(ValueError):
            discover.search(self.ix, "  ;; ")

    def test_fts_query_is_injection_safe(self):
        discover.sync(self.ix, BOARDS, get=FakeBoards(self.payloads))
        self.assertEqual(discover.search(self.ix, 'data" OR title:*')["hits"], [])

    def test_load_boards_json_csv_and_builtin(self):
        j = os.path.join(self.dir, "b.json")
        json.dump({"boards": [{"ats": "Greenhouse", "slug": "acme"}, "lever:beta", {"ats": "workday", "slug": "x"},
                              {"ats": "ashby", "slug": "../etc"}, "lever:beta"]}, open(j, "w"))
        self.assertEqual([(b["ats"], b["slug"]) for b in discover.load_boards(j)], [("greenhouse", "acme"), ("lever", "beta")])
        c = os.path.join(self.dir, "b.csv")
        open(c, "w").write("ats,slug,company\nashby,acme,Acme\n")
        self.assertEqual(discover.load_boards(c), [{"ats": "ashby", "slug": "acme", "company": "Acme"}])
        builtin = discover.load_boards("builtin")
        self.assertGreaterEqual(len(builtin), 40)
        self.assertEqual({b["ats"] for b in builtin}, {"greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "workable", "workday"})

    def test_ssrf_guard_applies_to_board_fetches(self):
        with mock.patch.object(L, "check_url_safe", return_value="blocked: private address"):
            r = discover.http_get("https://api.lever.co/v0/postings/beta")
        self.assertEqual(r["error"], "blocked: private address")

    def test_cli_discover_and_search(self):
        ix = os.path.join(self.dir, "cli.db")
        bl = os.path.join(self.dir, "b.json")
        json.dump(BOARDS[:3], open(bl, "w"))
        out = io.StringIO()
        with mock.patch.object(discover, "http_get", FakeBoards(self.payloads)), redirect_stdout(out):
            orig = discover.sync
            with mock.patch.object(discover, "sync", lambda *a, **k: orig(*a, **{**k, "get": discover.http_get})):
                self.assertEqual(cli.main(["discover", "--boards", bl, "--index", ix]), 0)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["--db", os.path.join(self.dir, "none.db"), "search", "pytorch", "--index", ix]), 0)
        self.assertEqual(json.loads(out.getvalue())["hits"][0]["employer"], "Beta")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli.main(["search", "x", "--index", os.path.join(self.dir, "missing.db")]), 3)


class TailorPrepTests(_NoSSRF):
    def setUp(self):
        super().setUp()
        self.led = LG.Ledger(os.path.join(self.dir, "jobs.db"))
        self.addCleanup(self.led.close)
        self.log = receipts.ReceiptLog(os.path.join(self.dir, "r.jsonl"))
        text = ("Data Engineer\nRequirements\n- 3+ years of experience with Python and SQL\n- Experience with Docker\n"
                "- Experience with Kubernetes and Terraform\nNice to have\n- Experience with Airflow\n"
                "Willingness to relocate is a plus. This is a hybrid role.")
        self.pid, _ = self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", employer="Acme",
                                              title="Data Engineer", location="Remote", status="LIVE",
                                              preflight_verdict="PASS", verified=True, raw={"text": text})

    def test_tailor_brief_uses_real_requirement_lines(self):
        b = tailor.tailor(self.led, self.pid, DUMMY_PROFILE, export_prompt=True)
        all_lines = [r["text"] for k in b["requirements"] for r in b["requirements"][k]]
        self.assertIn("Experience with Kubernetes and Terraform", all_lines)
        self.assertEqual([r["text"] for r in b["requirements"]["missing"]][:1], ["Experience with Kubernetes and Terraform"])
        self.assertEqual(b["keyword_gaps"][0]["term"], "kubernetes")
        align = {m["requirement"]: m for m in b["bullet_alignment"]}
        self.assertEqual(align["Experience with Docker"]["evidence"][0]["source"], "projects:Pipeline")
        self.assertTrue(align["Experience with Kubernetes and Terraform"]["action"].startswith("gap"))
        self.assertIn("never invent", b["llm_prompt"])
        self.assertIn("## Missing", tailor.brief_markdown(b))
        self.assertEqual(b, tailor.tailor(self.led, self.pid, DUMMY_PROFILE, export_prompt=True))  # deterministic

    def test_tailor_refuses_non_live(self):
        self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", status="CLOSED")
        with self.assertRaises(ValueError):
            tailor.tailor(self.led, self.pid, DUMMY_PROFILE)

    def test_prep_apply_packet_and_receipt(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            p = tailor.prep_apply(self.led, self.pid, DUMMY_PROFILE, receipts=self.log)
        self.assertEqual(p["ats"], "greenhouse")
        self.assertEqual((p["fields"]["first_name"], p["fields"]["last_name"]), ("Test", "Person"))
        self.assertEqual(p["fields"]["requires_sponsorship"], "No")
        self.assertFalse(p["submitted"])
        self.assertTrue(p["valid"])
        keys = [q["key"] for q in p["questions"]]
        self.assertIn("relocation", keys)
        self.assertIn("work_mode", keys)
        self.assertEqual(next(q for q in p["questions"] if q["key"] == "relocation")["draft_answer"], "Open to discussing")
        self.assertIn("Press Submit yourself: JobLens never submits applications", p["human_checklist"])
        rec = json.loads(open(self.log.path).read().splitlines()[-1])
        self.assertEqual((rec["status"], rec["receipt_hash"]), ("PREP_APPLY", p["receipt_hash"]))
        self.assertEqual(self.led.applications_for(self.pid)[0]["status"], "PLANNED")
        self.assertFalse(self.led.is_handled(self.pid))

    def _refused(self, **upd):
        self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", **upd)
        with self.assertRaises(tailor.PrepApplyRefused) as cm:
            tailor.prep_apply(self.led, self.pid, DUMMY_PROFILE, receipts=self.log)
        rec = json.loads(open(self.log.path).read().splitlines()[-1])
        self.assertEqual(rec["status"], "PREP_APPLY_REFUSED")
        return cm.exception.reasons

    def test_gate_refuses_closed_expired_not_found_hard_stop(self):
        for st in ("CLOSED", "EXPIRED", "NOT_FOUND"):
            self.assertTrue(self._refused(status=st)[0].startswith(f"status {st}"))
        self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", status="LIVE")
        self.assertTrue(self._refused(status="UNVERIFIED")[0].startswith("status UNVERIFIED"))
        self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", status="LIVE")
        self.assertTrue(self._refused(preflight_verdict="HARD_STOP")[0].startswith("pre-flight HARD_STOP"))

    def test_gate_refuses_already_applied_and_never_downgrades(self):
        self.led.record_application(self.pid, status="APPLIED")
        self.assertIn("already handled (APPLIED)", self._refused())
        p = tailor.prep_apply(self.led, self.pid, DUMMY_PROFILE, receipts=self.log, force=True)
        self.assertTrue(p["forced"])
        self.assertEqual(self.led.applications_for(self.pid)[0]["status"], "APPLIED")
        rec = json.loads(open(self.log.path).read().splitlines()[-1])
        self.assertTrue(rec["reason"].startswith("FORCED over"))
        self.assertTrue(receipts.verify_file(self.log.path)[0])

    def test_profile_validation_and_missing_fields(self):
        p = tailor.prep_apply(self.led, self.pid, {"name": "Test Person", "email": "bad", "links": {"x": "ftp://a"}},
                              receipts=self.log)
        self.assertFalse(p["valid"])
        self.assertIn("email missing or invalid", p["profile_problems"])
        self.assertIn("Fill missing field: phone", p["human_checklist"])

    def test_field_maps_per_ats(self):
        self.assertIn("urls[GitHub]", tailor.field_map("lever", DUMMY_PROFILE)[0])
        self.assertIn("_systemfield_email", tailor.field_map("ashby", DUMMY_PROFILE)[0])
        self.assertEqual(tailor.ats_of("https://jobs.ashbyhq.com/acme/1"), "ashby")

    def test_cli_prep_apply_exit_codes(self):
        prof = os.path.join(self.dir, "p.json")
        json.dump(DUMMY_PROFILE, open(prof, "w"))
        db, rc = os.path.join(self.dir, "jobs.db"), os.path.join(self.dir, "r.jsonl")
        self.led.upsert_posting("https://job-boards.greenhouse.io/acme/jobs/7", status="CLOSED")
        self.led.db.commit()
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--db", db, "--receipts", rc, "prep-apply", str(self.pid), "--profile", prof]), 7)
            self.assertEqual(cli.main(["--db", db, "--receipts", rc, "prep-apply", str(self.pid), "--profile", prof,
                                       "--force", "--out", os.path.join(self.dir, "pk")]), 0)
            self.assertEqual(cli.main(["--db", db, "tailor", str(self.pid), "--profile", prof]), 3)  # not LIVE
        self.assertTrue(os.path.exists(os.path.join(self.dir, "pk.md")))


class McpTests(_NoSSRF):
    def test_new_tools_listed_and_prep_apply_refusal_is_structured(self):
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        for n in ("joblens_discover_boards", "joblens_search_discovered", "joblens_tailor", "joblens_prep_apply"):
            self.assertIn(n, names)
        self.assertEqual(len(names), 12)
        db = os.path.join(self.dir, "m.db")
        led = LG.Ledger(db)
        pid, _ = led.upsert_posting("https://jobs.lever.co/acme/1", employer="Acme", title="X", status="EXPIRED",
                                    raw={"text": "x"})
        led.close()
        with mock.patch.dict(os.environ, {"JOBLENS_RECEIPTS": os.path.join(self.dir, "m.jsonl")}):
            r = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "joblens_prep_apply", "arguments": {"posting_id": str(pid), "profile": DUMMY_PROFILE, "db": db}}})
        body = json.loads(r["result"]["content"][0]["text"])
        self.assertTrue(body["refused"])
        self.assertFalse(body["submitted"])


if __name__ == "__main__":
    unittest.main()
