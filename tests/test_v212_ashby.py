"""v2.1.2: Ashby public posting API verification, plus CLOSED staying CLOSED through transient errors.
Offline: every payload is mocked (synthetic company, zero personal data)."""
import gzip
import http.server
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from joblens import __version__, ashby, ledger as LG, liveness as L, mcp_server, pipeline, receipts, scorer

ORG = "acme"
JOB = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
URL = f"https://jobs.ashbyhq.com/{ORG}/{JOB}"
API = f"https://api.ashbyhq.com/posting-api/job-board/{ORG}"

DESC = ("<p>Acme builds friendly analytics tools &amp; pipelines for teams everywhere. " * 3 + "</p>"
        "<p><strong>What you'll do</strong></p><ul><li><p>Build data pipelines</p></li></ul>"
        "<p><strong>What we're looking for</strong></p>"
        "<ul><li><p>3+ years of experience with Python and SQL</p></li>"
        "<li><p>Familiarity with Docker</p></li></ul>"
        "<p><strong>Nice to have</strong></p><ul><li><p>Experience with Airflow</p></li></ul>"
        "<p><strong>What we offer</strong></p><ul><li><p>Snacks</p></li></ul>")


def job(**kw):
    d = {"id": JOB, "title": "Data Engineer &amp; Analyst".replace("&amp;", "&"), "location": "Remote - United States",
         "isListed": True, "isRemote": True, "workplaceType": "Remote", "department": "Data", "team": "Platform",
         "employmentType": "FullTime", "descriptionHtml": DESC, "descriptionPlain": "plain",
         "jobUrl": URL, "applyUrl": URL + "/application"}
    d.update(kw)
    return d


def board(*jobs):
    return json.dumps({"apiVersion": "1", "jobs": list(jobs)})


class FakeFetcher:
    """Serves the Ashby board API and (optionally) the JS-shell page."""

    def __init__(self, api=None, status=200, error=None, shell=True):
        self.api, self.status, self.error, self.shell, self.calls = api, status, error, shell, []

    def fetch(self, url):
        self.calls.append(url)
        if url.startswith("https://api.ashbyhq.com/"):
            if self.error:
                return L.FetchResult(None, url, error=self.error)
            return L.FetchResult(self.status, url, self.api if self.api is not None else "")
        return L.FetchResult(200, url, "<html><head><title>x</title></head><body><div id='root'></div><script>app()</script></body></html>")


class ParseTests(unittest.TestCase):
    def test_parse_url(self):
        self.assertEqual(ashby.parse_url(URL), (ORG, JOB))
        self.assertEqual(ashby.parse_url(URL + "/application"), (ORG, JOB))
        self.assertEqual(ashby.parse_url(URL.upper().replace("HTTPS://JOBS.ASHBYHQ.COM", "https://jobs.ashbyhq.com") + "?utm_source=x")[1], JOB)

    def test_not_a_posting(self):
        for u in (f"https://jobs.ashbyhq.com/{ORG}", f"https://jobs.ashbyhq.com/{ORG}/not-a-uuid",
                  f"https://boards.greenhouse.io/{ORG}/jobs/1", f"https://jobs.ashbyhq.com.evil.test/{ORG}/{JOB}",
                  f"https://evil.test/jobs.ashbyhq.com/{ORG}/{JOB}", f"http://127.0.0.1/{ORG}/{JOB}"):
            self.assertIsNone(ashby.parse_url(u), u)

    def test_board_url_encodes_the_org(self):
        self.assertEqual(ashby.board_url("a/../b"), "https://api.ashbyhq.com/posting-api/job-board/a%2F..%2Fb")


class VerifyTests(unittest.TestCase):
    def test_live(self):
        f = FakeFetcher(board(job(), job(id=OTHER, title="Other")))
        v = L.classify(URL, fetcher=f)
        self.assertEqual(v.status, L.LIVE)
        self.assertEqual((v.title, v.location, v.work_mode, v.employer), ("Data Engineer & Analyst", "Remote - United States", "remote", ORG))
        self.assertEqual(f.calls, [API])  # the JS-shell page is never needed
        self.assertNotIn("&amp;", v.text)
        self.assertIn("3+ years of experience with Python and SQL", v.structured)

    def test_live_through_application_url_and_case(self):
        f = FakeFetcher(board(job(id=JOB.upper())))
        self.assertEqual(L.classify(URL + "/application", fetcher=f).status, L.LIVE)

    def test_missing_job_id_is_closed_never_live_or_unverified(self):
        v = L.classify(URL, fetcher=FakeFetcher(board(job(id=OTHER))))
        self.assertEqual(v.status, L.CLOSED)
        self.assertIn("not among them", v.reason)
        self.assertFalse(v.live)

    def test_empty_board_is_closed(self):
        self.assertEqual(L.classify(URL, fetcher=FakeFetcher(board())).status, L.CLOSED)

    def test_board_404_is_not_found(self):
        v = L.classify(URL, fetcher=FakeFetcher(status=404))
        self.assertEqual(v.status, L.NOT_FOUND)
        self.assertIn(ORG, v.reason)

    def test_blocked_and_server_errors_are_never_live(self):
        self.assertEqual(L.classify(URL, fetcher=FakeFetcher(status=429)).status, L.BLOCKED)
        self.assertEqual(L.classify(URL, fetcher=FakeFetcher(status=403)).status, L.BLOCKED)
        self.assertEqual(L.classify(URL, fetcher=FakeFetcher(status=503)).status, L.ERROR)

    def test_network_error_is_error_with_clean_reason(self):
        v = L.classify(URL, fetcher=FakeFetcher(error="URLError: timed out"))
        self.assertEqual(v.status, L.ERROR)
        self.assertIn("Ashby board API", v.reason)

    def test_unexpected_json_falls_back_to_page_path_unverified(self):
        for body in ("not json", json.dumps({"jobs": "nope"}), json.dumps([1, 2]), ""):
            v = L.classify(URL, fetcher=FakeFetcher(body))
            self.assertEqual(v.status, L.UNVERIFIED, body)

    def test_unlisted_posting_is_not_live(self):
        v = L.classify(URL, fetcher=FakeFetcher(board(job(isListed=False))))
        self.assertEqual(v.status, L.UNVERIFIED)
        self.assertIn("unlisted", v.reason)

    def test_ssrf_guard_still_applies(self):
        f = FakeFetcher(board(job()))
        with mock.patch.dict(os.environ, {"JOBLENS_ALLOW_PRIVATE": ""}):
            self.assertEqual(L.classify("http://127.0.0.1/x", fetcher=f).status, L.ERROR)
            self.assertEqual(L.classify("file:///etc/passwd", fetcher=f).status, L.ERROR)
        self.assertEqual(f.calls, [])

    def test_allow_private_does_not_redirect_ashby_calls_to_other_hosts(self):
        f = FakeFetcher(board(job()))
        with mock.patch.dict(os.environ, {"JOBLENS_ALLOW_PRIVATE": "1"}):
            L.classify(f"https://jobs.ashbyhq.com.evil.test/{ORG}/{JOB}", fetcher=f)
            L.classify(URL, fetcher=f)
        self.assertNotIn("evil", " ".join(f.calls).replace("https://jobs.ashbyhq.com.evil.test/%s/%s" % (ORG, JOB), ""))
        self.assertEqual([c for c in f.calls if c.startswith("https://api.ashbyhq.com")], [API])

    def test_api_host_blocked_by_ssrf_guard_is_an_error(self):
        f = FakeFetcher(board(job()))
        real = L.check_url_safe
        with mock.patch.object(L, "check_url_safe", side_effect=lambda u: "refusing private address" if "api.ashbyhq" in u else real(u)):
            v = L.classify(URL, fetcher=f)
        self.assertEqual(v.status, L.ERROR)
        self.assertEqual(f.calls, [])

    def test_board_cache_downloads_each_org_once(self):
        f, cache = FakeFetcher(board(job(), job(id=OTHER))), {}
        L.classify(URL, fetcher=f, board_cache=cache)
        L.classify(f"https://jobs.ashbyhq.com/{ORG}/{OTHER}", fetcher=f, board_cache=cache)
        self.assertEqual(len(f.calls), 1)

    def test_failed_downloads_are_not_cached(self):
        cache = {}
        L.classify(URL, fetcher=FakeFetcher(status=503), board_cache=cache)
        self.assertEqual(cache, {})
        self.assertEqual(L.classify(URL, fetcher=FakeFetcher(board(job())), board_cache=cache).status, L.LIVE)

    def test_non_ashby_urls_are_untouched(self):
        f = FakeFetcher(board(job()))
        v = L.classify("https://boards.greenhouse.io/acme/jobs/1", fetcher=f)
        self.assertEqual(f.calls, ["https://boards.greenhouse.io/acme/jobs/1"])
        self.assertNotEqual(v.status, L.LIVE)


class ExtractionTests(unittest.TestCase):
    def test_bold_paragraph_headings_give_sections(self):
        reqs = scorer.extract_requirements(ashby.job_text(job()))
        got = {r["text"]: r["kind"] for r in reqs}
        self.assertEqual(got, {"3+ years of experience with Python and SQL": "required", "Familiarity with Docker": "required",
                               "Experience with Airflow": "preferred"})

    def test_thrive_heading_is_a_requirements_section(self):
        html = ("<h2><strong>In this role, you will</strong></h2><ul><li>Ship things</li></ul>"
                "<h2><strong>You might thrive in this role if you:</strong></h2><ul><li><p>Know SQL well</p></li><li><p>Write Python daily</p></li></ul>"
                "<p><strong>About Acme</strong></p><p>Acme is a company that must succeed.</p>")
        got = [r["text"] for r in scorer.extract_requirements(ashby.description_text(html))]
        self.assertEqual(got, ["Know SQL well", "Write Python daily"])

    def test_metadata_fields(self):
        self.assertEqual(ashby.location_of({"location": "", "address": {"postalAddress": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}}), "Austin, TX, US")
        self.assertIsNone(ashby.location_of({}))
        self.assertEqual(ashby.work_mode_of({"workplaceType": "OnSite"}), "onsite")
        self.assertEqual(ashby.work_mode_of({"workplaceType": "Hybrid"}), "hybrid")
        self.assertEqual(ashby.work_mode_of({"isRemote": True}), "remote")
        self.assertIsNone(ashby.work_mode_of({}))


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.led = LG.Ledger(os.path.join(self.dir, "jobs.db"))
        self.addCleanup(self.led.close)
        self.log = receipts.ReceiptLog(os.path.join(self.dir, "r.jsonl"))
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def ingest(self, fetcher, urls=(URL,)):
        return pipeline.ingest(self.led, pipeline.collect_candidates(urls=list(urls)), fetcher=fetcher, receipts=self.log,
                               profile={"skills": ["python", "sql"], "tools": ["docker"], "years_experience": 4})

    def test_ashby_goes_through_the_same_stages_as_greenhouse(self):
        res = self.ingest(FakeFetcher(board(job())))
        self.assertEqual(res["counts"]["new"], 1)
        self.assertEqual(res["counts"]["preflight_pass"], 1)
        row = self.led.get_posting(URL)
        self.assertEqual((row["status"], row["ats_type"], row["employer"], row["title"], row["location"], row["work_mode"], row["preflight_verdict"]),
                         ("LIVE", "ashby", ORG, "Data Engineer & Analyst", "Remote - United States", "remote", "PASS"))
        self.assertEqual(row["coverage_score"], 80.0)  # 2 required matched (weight 1 each), 1 preferred missing (weight .5)
        self.assertEqual(receipts.verify_file(self.log.path), (True, 2, []))
        last = [json.loads(l) for l in open(self.log.path)]
        self.assertEqual([r["status"] for r in last][:1], ["LIVE"])
        self.assertEqual(len(last), 2)  # gate receipt + pre-flight receipt, hash-chained

    def test_hard_stop_text_in_ashby_json_is_caught(self):
        d = job(descriptionHtml="<p>" + "Acme builds tools. " * 20 + "</p><p><strong>Requirements</strong></p><ul><li>8+ years of experience</li></ul>")
        res = self.ingest(FakeFetcher(board(d)))
        self.assertEqual(res["counts"]["preflight_hard_stop"], 1)

    def test_two_postings_one_board_download(self):
        f = FakeFetcher(board(job(), job(id=OTHER, title="Analytics Engineer")))
        res = self.ingest(f, [URL, f"https://jobs.ashbyhq.com/{ORG}/{OTHER}"])
        self.assertEqual(res["counts"]["new"], 2)
        self.assertEqual([c for c in f.calls if "api.ashbyhq" in c], [API])

    def test_missing_job_is_recorded_closed_not_live(self):
        res = self.ingest(FakeFetcher(board(job(id=OTHER))))
        self.assertEqual(res["counts"].get("closed"), 1)
        self.assertEqual(self.led.get_posting(URL)["status"], "CLOSED")

    def test_closed_survives_a_transient_error_on_the_next_run(self):
        self.ingest(FakeFetcher(board()))
        self.assertEqual(self.led.get_posting(URL)["status"], "CLOSED")
        self.ingest(FakeFetcher(error="URLError: timed out"))
        self.assertEqual(self.led.get_posting(URL)["status"], "CLOSED")
        self.ingest(FakeFetcher(status=429))
        self.assertEqual(self.led.get_posting(URL)["status"], "CLOSED")

    def test_closed_becomes_live_when_a_fresh_check_confirms_live(self):
        self.ingest(FakeFetcher(board()))
        self.ingest(FakeFetcher(board(job())))
        self.assertEqual(self.led.get_posting(URL)["status"], "LIVE")

    def test_mcp_server_reports_the_package_version(self):
        self.assertEqual(__version__, "2.2.0")
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(r["result"]["serverInfo"], {"name": "joblens", "version": "2.2.0"})


class _Handler(http.server.BaseHTTPRequestHandler):
    payload = b""

    def do_GET(self):
        body = gzip.compress(type(self).payload)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class FetchJsonTests(unittest.TestCase):
    def serve(self, payload):
        _Handler.payload = payload
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/"

    def test_gzip_json_beyond_the_html_cap_is_read(self):
        big = json.dumps({"jobs": [{"id": "x", "pad": "y" * 2_000_000}]}).encode()
        with mock.patch.dict(os.environ, {"JOBLENS_ALLOW_PRIVATE": "1"}):
            r = L.UrllibFetcher().fetch_json(self.serve(big))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(json.loads(r.text)["jobs"][0]["pad"]), 2_000_000)

    def test_body_over_the_json_cap_is_an_error_not_a_truncated_success(self):
        with mock.patch.dict(os.environ, {"JOBLENS_ALLOW_PRIVATE": "1"}):
            r = L.UrllibFetcher().fetch_json(self.serve(b"x" * 5000), max_bytes=1000)
        self.assertIsNone(r.status)
        self.assertIn("larger than", r.error)

    def test_private_targets_still_refused_without_the_override(self):
        with mock.patch.dict(os.environ, {"JOBLENS_ALLOW_PRIVATE": ""}):
            r = L.UrllibFetcher().fetch_json(self.serve(b"{}"))
        self.assertIsNone(r.status)


if __name__ == "__main__":
    unittest.main()
