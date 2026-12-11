"""v2.3.0: public job-board scraping and the SmartRecruiters / Recruitee / Workable / Workday adapters.
Offline: every payload is mocked; synthetic companies only, zero personal data."""
import io
import json
import os
import tempfile
import threading
import unittest
import warnings
from contextlib import redirect_stdout
from unittest import mock

from joblens import cli, discover, ledger as LG, liveness as L, mcp_server, receipts, scrape

warnings.simplefilter("ignore", ResourceWarning)


def ok(body, headers=None):
    return {"status": 200, "headers": headers or {}, "body": json.dumps(body).encode(), "error": None}


def fail(code):
    return {"status": code, "headers": {}, "body": b"", "error": f"HTTP {code}"}


class Router:
    """Fake http_get: first matching substring wins; records calls (thread-safe)."""

    def __init__(self, routes):
        self.routes, self.calls, self.lock = routes, [], threading.Lock()

    def __call__(self, url, headers=None, data=None, **_):
        with self.lock:
            self.calls.append((url, dict(headers or {}), data))
        for key, resp in self.routes.items():
            if key in url:
                return resp(url, headers or {}, data) if callable(resp) else resp
        return fail(404)


SR_PAGE = lambda off, n, total: {"offset": off, "limit": 100, "totalFound": total, "content": [
    {"id": str(1000 + off + i), "name": f"Engineer {off + i}", "company": {"name": "Acme"}, "releasedDate": "2026-12-01T00:00:00Z",
     "location": {"city": "Austin", "region": "TX", "country": "us", "remote": i == 0}} for i in range(n)]}
RECRUITEE = {"offers": [{"id": 7, "title": "Backend Developer", "company_name": "Beta BV", "location": "Amsterdam, Netherlands",
                         "careers_url": "https://beta.recruitee.com/o/backend-developer", "description": "<p>Go &amp; Postgres</p>",
                         "published_at": "2026-12-09 10:27:30 UTC", "status": "published"},
                        {"id": 8, "title": "Draft", "careers_url": "https://beta.recruitee.com/o/draft", "status": "draft"}]}
WORKABLE = {"name": "Gamma Ltd", "jobs": [{"title": "Data Analyst", "shortcode": "AB12CD", "url": "https://apply.workable.com/j/AB12CD",
                                           "city": "Athens", "country": "Greece", "telecommuting": True, "published_on": "2026-11-10"}]}
WD_PAGE = lambda off, n, total: {"total": total, "jobPostings": [
    {"title": f"Analyst {off + i}", "externalPath": f"/job/Baltimore-MD/Analyst_R{off + i}", "locationsText": "Baltimore, MD",
     "postedOn": "Posted Today"} for i in range(n)]}


class AtsAdapterTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        self.dir = tempfile.mkdtemp()
        self.ix = discover.Index(os.path.join(self.dir, "d.db"))
        self.addCleanup(self.ix.close)

    def test_seven_ats_supported_and_urls(self):
        self.assertEqual(len(discover.SUPPORTED_ATS), 7)
        self.assertEqual(discover.api_url("recruitee", "beta"), "https://beta.recruitee.com/api/offers/")
        self.assertEqual(discover.api_url("workable", "gamma"), "https://apply.workable.com/api/v1/widget/accounts/gamma")
        self.assertEqual(discover.api_url("smartrecruiters", "acme", page=2),
                         "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset=200")
        self.assertEqual(discover.api_url("workday", "acme.wd5/Careers"), "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs")

    def test_slug_validation_blocks_host_injection(self):
        n = discover._norm_board
        self.assertIsNone(n({"ats": "recruitee", "slug": "evil.com/x"}))
        self.assertIsNone(n({"ats": "recruitee", "slug": "a.b"}))
        self.assertIsNone(n({"ats": "workday", "slug": "../x"}))
        self.assertIsNone(n({"ats": "workday", "slug": "acme"}))
        self.assertIsNone(n({"ats": "workday", "slug": "acme.evil.com/site"}))
        self.assertEqual(n({"ats": "workday", "slug": "acme.wd5/Careers"})["slug"], "acme.wd5/Careers")
        self.assertEqual(n({"ats": "recruitee", "slug": "Beta"})["slug"], "beta")

    def test_parsers(self):
        sr = discover.parse_board("smartrecruiters", "acme", SR_PAGE(0, 2, 2))
        self.assertEqual((sr[0]["employer"], sr[0]["url"]), ("Acme", "https://jobs.smartrecruiters.com/acme/1000"))
        self.assertIn("(Remote)", sr[0]["location"])
        rc = discover.parse_board("recruitee", "beta", RECRUITEE)
        self.assertEqual([r["title"] for r in rc], ["Backend Developer"])
        self.assertEqual(rc[0]["snippet"], "Go & Postgres")
        wk = discover.parse_board("workable", "gamma", WORKABLE)
        self.assertEqual((wk[0]["employer"], wk[0]["location"]), ("Gamma Ltd", "Athens, Greece (Remote)"))
        wd = discover.parse_board("workday", "acme.wd5/Careers", WD_PAGE(0, 1, 1), "Acme")
        self.assertEqual(wd[0]["url"], "https://acme.wd5.myworkdayjobs.com/Careers/job/Baltimore-MD/Analyst_R0")

    def test_smartrecruiters_paging_and_etag_304(self):
        def sr(url, headers, data):
            if headers.get("If-None-Match") == 'W/"e1"':
                return {"status": 304, "headers": {"etag": 'W/"e1"'}, "body": b"", "error": None}
            off = int(url.rsplit("offset=", 1)[1])
            return ok(SR_PAGE(off, 100 if off == 0 else 50, 150), {"etag": 'W/"e1"'})
        get = Router({"smartrecruiters": sr})
        b = [{"ats": "smartrecruiters", "slug": "acme", "company": "Acme"}]
        r = discover.sync(self.ix, b, get=get)
        self.assertEqual((r["outcomes"], r["roles_written"]), ({"updated": 1}, 150))
        self.assertEqual(discover.sync(self.ix, b, get=get)["outcomes"], {"not_modified": 1})

    def test_workday_posts_pages_and_hash_skip(self):
        get = Router({"myworkdayjobs.com": lambda u, h, d: ok(WD_PAGE(d["offset"], 20 if d["offset"] < 40 else 5, 45))})
        b = [{"ats": "workday", "slug": "acme.wd5/Careers", "company": "Acme"}]
        r = discover.sync(self.ix, b, get=get)
        self.assertEqual(r["roles_written"], 45)
        self.assertEqual([c[2]["offset"] for c in get.calls], [0, 20, 40])
        self.assertEqual(discover.sync(self.ix, b, get=get)["outcomes"], {"unchanged_hash": 1})  # no ETag: body hash
        self.assertEqual(discover.search(self.ix, "analyst", ats="workday")["hits"][0]["location"], "Baltimore, MD")

    def test_page_error_is_a_board_error_not_partial_data(self):
        get = Router({"myworkdayjobs.com": lambda u, h, d: ok(WD_PAGE(0, 20, 45)) if d["offset"] == 0 else fail(500)})
        r = discover.sync(self.ix, [{"ats": "workday", "slug": "acme.wd5/Careers"}], get=get)
        self.assertEqual(r["outcomes"], {"error": 1})
        self.assertEqual(self.ix.stats()["roles_total"], 0)

    def test_429_is_retried_then_reported(self):
        seq = iter([fail(429), ok(WD_PAGE(0, 5, 5))])
        get = Router({"myworkdayjobs.com": lambda u, h, d: next(seq)})
        with mock.patch.object(discover, "RETRY_429", (0, 0)):
            r = discover.sync(self.ix, [{"ats": "workday", "slug": "acme.wd5/Careers"}], get=get)
            self.assertEqual((r["outcomes"], r["roles_written"]), ({"updated": 1}, 5))
            always = Router({"myworkdayjobs.com": fail(429)})
            r = discover.sync(self.ix, [{"ats": "workday", "slug": "other.wd5/Careers"}], get=always)
        self.assertEqual(r["outcomes"], {"error": 1})
        self.assertEqual(len(always.calls), 3)

    def test_recruitee_and_workable_sync(self):
        get = Router({"recruitee.com": ok(RECRUITEE), "workable.com": ok(WORKABLE)})
        r = discover.sync(self.ix, [{"ats": "recruitee", "slug": "beta"}, {"ats": "workable", "slug": "gamma"}], get=get)
        self.assertEqual(r["roles_written"], 2)
        self.assertEqual(discover.search(self.ix, "data analyst")["hits"][0]["employer"], "Gamma Ltd")


# ------------------------------------------------------------------ scraping

REMOTIVE = {"jobs": [{"url": "https://remotive.com/remote-jobs/software-dev/senior-data-engineer-1", "title": "Senior Data Engineer",
                      "company_name": "Acme Inc.", "candidate_required_location": "USA", "publication_date": "2026-12-08T21:48:02",
                      "description": "<p>Pipelines</p>"}]}
REMOTEOK = [{"legal": "credit Remote OK"},
            {"id": "1", "position": "Sr. Data Engineer", "company": "Acme", "location": "US Only", "epoch": 1796923204,
             "url": "https://remoteok.com/remote-jobs/1", "description": "x"},
            {"id": "2", "position": "Product Designer", "company": "Delta", "location": "Worldwide",
             "url": "https://remoteok.com/remote-jobs/2"}]
ARBEITNOW = {"data": [{"url": "https://www.arbeitnow.com/jobs/data-engineer-berlin", "title": "Data Engineer", "company_name": "Epsilon GmbH",
                       "location": "Berlin", "remote": False, "created_at": 1796923204}]}
JOBICY = {"jobs": [{"url": "https://jobicy.com/jobs/1-data-engineer", "jobTitle": "Data Engineer", "companyName": "Zeta",
                    "jobGeo": "USA", "pubDate": "2026-12-11T13:37:01+00:00", "jobExcerpt": "ETL"}]}
HIMALAYAS = {"jobs": [{"title": "Data Engineer (Remote)", "companyName": "Eta Labs", "locationRestrictions": ["United States"],
                       "applicationLink": "https://himalayas.app/companies/eta/jobs/data-engineer", "pubDate": 1795109232}]}
HN_STORIES = {"hits": [{"objectID": "900", "title": "Ask HN: Who is hiring? (December 2026)"}]}
HN_COMMENTS = {"hits": [{"objectID": "901", "parent_id": 900, "created_at": "2026-12-01T16:00:00Z",
                         "comment_text": "Theta Robotics | Senior Data Engineer | Baltimore, MD | Full-time<p>We build robots."},
                        {"objectID": "902", "parent_id": 901, "comment_text": "reply | not a job"},
                        {"objectID": "903", "parent_id": 900, "comment_text": "SEEKING WORK | Data Engineer | Remote"}]}


def routes(**over):
    r = {"remotive.com/api": ok(REMOTIVE), "remoteok.com/api": ok(REMOTEOK), "arbeitnow.com/api": ok(ARBEITNOW),
         "jobicy.com/api": ok(JOBICY), "himalayas.app/jobs/api": ok(HIMALAYAS),
         "search_by_date": ok(HN_STORIES), "hn.algolia.com/api/v1/search?": ok(HN_COMMENTS)}
    r.update(over)
    return Router(r)


class ScrapeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = os.path.join(self.dir, "cache")
        self.src = [s for s in scrape.DEFAULT_SOURCES if s not in ("ats_index", "linkedin")]  # linkedin: test_v231

    def run_scrape(self, get, **kw):
        kw.setdefault("sources", self.src)
        return scrape.scrape("data engineer", get=get, cache_dir=self.cache, **kw)

    def test_every_adapter_normalizes(self):
        get = routes()
        for name in self.src:
            st, rows = scrape.SOURCES[name]("data engineer", None, False, 50, get, cache=None)
            self.assertTrue(rows, name)
            for r in rows:
                self.assertEqual(set(r), {"url", "title", "employer", "location", "source", "posted_at", "snippet", "remote"})
                self.assertTrue(r["url"].startswith("https://"), (name, r))
        hn = scrape.SOURCES["hn"]("data engineer", None, False, 50, get)[1]
        self.assertEqual(len(hn), 1)  # replies are not postings
        self.assertEqual((hn[0]["employer"], hn[0]["title"], hn[0]["location"]), ("Theta Robotics", "Senior Data Engineer", "Baltimore, MD"))

    def test_cross_board_dedup_by_url_and_employer_title(self):
        res = self.run_scrape(routes())
        titles = [(r["employer"], r["title"]) for r in res["rows"]]
        self.assertEqual(sum(1 for e, t in titles if e.startswith("Acme")), 1)  # Acme Inc. Senior == Acme Sr.
        acme = next(r for r in res["rows"] if r["employer"].startswith("Acme"))
        self.assertEqual(acme["also_on"], ["remoteok"])
        self.assertEqual(res["counts"]["duplicates_removed"], 3)  # 1 cross-board + 2 repeats of the 3 mocked arbeitnow pages
        self.assertNotIn("Product Designer", [t for _, t in titles])  # query filter

    def test_dedup_rules(self):
        rows = [scrape.row("https://a.example/1?utm_source=x", "Data Engineer", "Acme", "", "s1"),
                scrape.row("https://a.example/1", "Data Engineer II", "Other", "", "s2"),
                scrape.row("https://b.example/2", "Data Engineers", "ACME, LLC", "", "s3"),
                scrape.row("https://c.example/3", "Data Engineer", "Acme Bank", "", "s4")]
        kept, dup = scrape.dedupe(rows)
        self.assertEqual(dup, 2)
        self.assertEqual([r["source"] for r in kept], ["s1", "s4"])

    def test_one_blocked_source_never_sinks_the_run(self):
        get = routes(**{"remoteok.com/api": fail(403), "jobicy.com/api": fail(429),
                        "arbeitnow.com/api": lambda u, h, d: (_ for _ in ()).throw(RuntimeError("boom"))})
        res = self.run_scrape(get)
        st = res["sources"]
        self.assertEqual((st["remoteok"]["state"], st["jobicy"]["state"], st["arbeitnow"]["state"]),
                         ("blocked", "rate_limited", "error"))
        self.assertIn("boom", st["arbeitnow"]["error"])
        self.assertEqual(st["remotive"]["state"], "ok")
        self.assertGreater(res["counts"]["returned"], 0)
        self.assertEqual(res["counts"]["failed_sources"], 3)

    def test_location_matching(self):
        m = scrape.matches_location
        r = lambda loc, remote=None: scrape.row("https://x.example", "t", "e", loc, "s", remote=remote)
        self.assertTrue(m(r("Baltimore, MD"), "Maryland"))
        self.assertTrue(m(r("Remote - USA", True), "Maryland"))
        self.assertTrue(m(r("Worldwide", True), "United States"))
        self.assertFalse(m(r("Berlin"), "Maryland"))
        self.assertFalse(m(r("Mdina, Malta"), "Maryland"))
        self.assertFalse(m(r("Remote - UK", True), "United States"))
        self.assertTrue(m(r("Austin, TX"), "United States"))
        self.assertTrue(m(r("Remote", True), "remote"))
        self.assertFalse(m(r("Berlin", False), None, remote=True))

    def test_on_location_roles_rank_before_remote_eligible(self):
        res = scrape.scrape("data engineer", location="Maryland", sources=["remotive", "hn"], get=routes(), cache_dir=self.cache)
        self.assertEqual([(r["source"], r["location_match"]) for r in res["rows"]], [("hn", "exact"), ("remotive", "remote_eligible")])
        self.assertEqual(res["counts"]["location_exact"], 1)

    def test_query_matching_is_word_based(self):
        q = lambda t: scrape.matches_query(scrape.row("https://x.example", t, "e", "", "s"), "data engineer")
        self.assertTrue(q("Senior Data Engineer"))
        self.assertTrue(q("Data Engineering Manager"))
        self.assertFalse(q("Database Administrator"))

    def test_receipts_one_per_source_and_chain(self):
        log = receipts.ReceiptLog(os.path.join(self.dir, "r.jsonl"))
        res = self.run_scrape(routes(**{"remoteok.com/api": fail(403)}), receipts=log)
        lines = [json.loads(x) for x in open(log.path)]
        self.assertEqual([x["source"] for x in lines], [f"scrape:{s}" for s in self.src])
        self.assertTrue(all(x["status"] == "SCRAPE" for x in lines))
        self.assertTrue(lines[1]["reason"].startswith("blocked"))
        self.assertTrue(receipts.verify_file(log.path)[0])
        self.assertEqual(res["sources"]["remotive"]["receipt_hash"], lines[0]["receipt_hash"])

    def test_applied_roles_skipped(self):
        led = LG.Ledger(os.path.join(self.dir, "j.db"))
        self.addCleanup(led.close)
        pid, _ = led.upsert_posting("https://jobicy.com/jobs/1-data-engineer", employer="Zeta", title="Data Engineer", status="LIVE")
        led.record_application(pid, status="APPLIED")
        res = self.run_scrape(routes(), led=led)
        self.assertEqual(res["counts"]["already_applied"], 1)
        self.assertNotIn("Zeta", [r["employer"] for r in res["rows"]])

    def test_remotive_is_cached(self):
        get = routes()
        self.run_scrape(get, sources=["remotive"])
        self.run_scrape(get, sources=["remotive"])
        self.assertEqual(sum(1 for c in get.calls if "remotive" in c[0]), 1)

    def test_unknown_and_excluded_sources_rejected(self):
        with self.assertRaises(ValueError) as cm:
            self.run_scrape(routes(), sources=["indeed"])
        self.assertIn("403 bot wall", str(cm.exception))

    def test_ats_index_source_and_index_rows(self):
        ixp = os.path.join(self.dir, "ix.db")
        ix = discover.Index(ixp)
        discover.sync(ix, [{"ats": "workday", "slug": "acme.wd5/Careers", "company": "Acme"}],
                      get=Router({"myworkdayjobs.com": lambda u, h, d: ok({"total": 1, "jobPostings": [
                          {"title": "Data Engineer", "externalPath": "/job/Baltimore-MD/DE_R1", "locationsText": "Baltimore, MD"}]})}))
        res = scrape.scrape("data engineer", location="Maryland", sources=["ats_index", "hn"], get=routes(),
                            index_path=ixp, cache_dir=self.cache)
        self.assertEqual(sorted(r["source"] for r in res["rows"]), ["ats_index:workday", "hn"])
        self.assertEqual(scrape.index_rows(ix, res["rows"]), 2)
        self.assertEqual(discover.search(ix, "theta")["hits"][0]["ats"], "scrape")
        ix.close()

    def test_cli_and_mcp(self):
        out = io.StringIO()
        with mock.patch.object(discover, "http_get", routes()), redirect_stdout(out):
            rc = cli.main(["--db", os.path.join(self.dir, "none.db"), "--receipts", os.path.join(self.dir, "c.jsonl"),
                           "scrape", "--query", "data engineer", "--location", "United States", "--sources", "jobicy,himalayas",
                           "--json", "--cache-dir", self.cache])
        self.assertEqual(rc, 0)
        body = json.loads(out.getvalue())
        self.assertEqual(sorted(body["sources"]), ["himalayas", "jobicy"])
        self.assertEqual(body["counts"]["returned"], 2)
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertIn("joblens_scrape_jobs", [t["name"] for t in r["result"]["tools"]])


if __name__ == "__main__":
    unittest.main()
