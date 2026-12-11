import json
import os
import tempfile
import unittest
from unittest import mock

from joblens import cli, liveness as L, pipeline, receipts
from joblens.firecrawl import FirecrawlClient, FirecrawlError, FirecrawlFetcher

GOOD = "<title>Data Engineer</title>" + "Join us as a Data Engineer building pipelines. " * 10


class FakeHttp:
    """Records requests; replies by URL suffix."""
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append((url, payload, headers))
        for suffix, resp in self.replies.items():
            if url.endswith(suffix):
                return resp
        return 500, {}


class ClientTests(unittest.TestCase):
    def test_env_config_local_base_url_no_key(self):
        with mock.patch.dict(os.environ, {"FIRECRAWL_BASE_URL": "http://localhost:3002/"}, clear=True):
            c = FirecrawlClient.from_env()
        self.assertEqual(c.base_url, "http://localhost:3002")
        self.assertIsNone(c.api_key)
        self.assertTrue(c.configured)

    def test_unconfigured_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(FirecrawlClient.from_env().configured)

    def test_key_from_env_sent_as_bearer(self):
        http = FakeHttp({"/v1/search": (200, {"success": True, "data": []})})
        with mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-test"}, clear=True):
            c = FirecrawlClient.from_env(http=http)
        c.search("x")
        self.assertEqual(http.calls[0][2]["Authorization"], "Bearer fc-test")
        self.assertEqual(http.calls[0][0], "https://api.firecrawl.dev/v1/search")

    def test_no_key_no_auth_header(self):
        http = FakeHttp({"/v1/search": (200, {"success": True, "data": []})})
        FirecrawlClient(base_url="http://localhost:3002", api_key="", http=http).search("x")
        self.assertNotIn("Authorization", http.calls[0][2])

    def test_search_v1_and_v2_shapes(self):
        v1 = {"success": True, "data": [{"url": "https://a.test/1", "title": "A"}, {"title": "no url"}]}
        v2 = {"success": True, "data": {"web": [{"url": "https://b.test/2", "title": "B", "description": "d"}]}}
        c1 = FirecrawlClient(base_url="http://l", http=FakeHttp({"/v1/search": (200, v1)}))
        c2 = FirecrawlClient(base_url="http://l", version="v2", http=FakeHttp({"/v2/search": (200, v2)}))
        self.assertEqual([h["url"] for h in c1.search("q")], ["https://a.test/1"])
        self.assertEqual(c2.search("q")[0]["description"], "d")

    def test_errors_raise(self):
        for resp in ((402, {"error": "payment"}), (200, {"success": False, "error": "x"})):
            c = FirecrawlClient(base_url="http://l", http=FakeHttp({"/v1/search": resp}))
            with self.assertRaises(FirecrawlError):
                c.search("q")

    def test_scrape_maps_metadata(self):
        resp = {"success": True, "data": {"markdown": "# hi", "metadata": {"statusCode": 404, "sourceURL": "https://a.test/x", "title": "T"}}}
        c = FirecrawlClient(base_url="http://l", http=FakeHttp({"/v1/scrape": (200, resp)}))
        r = c.scrape("https://a.test/x")
        self.assertEqual((r["status_code"], r["title"], r["markdown"]), (404, "T", "# hi"))

    def test_fetcher_falls_back_on_firecrawl_error(self):
        c = FirecrawlClient(base_url="http://l", http=FakeHttp({}))
        fb = mock.Mock(); fb.fetch.return_value = L.FetchResult(200, "u", "fallback")
        r = FirecrawlFetcher(c, fallback=fb).fetch("https://a.test/x")
        self.assertEqual(r.text, "fallback")

    def test_fetcher_passes_404_through(self):
        resp = {"success": True, "data": {"markdown": "", "metadata": {"statusCode": 404}}}
        c = FirecrawlClient(base_url="http://l", http=FakeHttp({"/v1/scrape": (200, resp)}))
        self.assertEqual(FirecrawlFetcher(c).fetch("https://a.test/x").status, 404)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start(); self.addCleanup(p.stop)
        self.d = tempfile.mkdtemp()
        self.log = receipts.ReceiptLog(os.path.join(self.d, "receipts.jsonl"))

    def client_and_fetcher(self):
        hits = [{"url": "https://ok.test/job/1", "title": "Data Engineer"},
                {"url": "https://gone.test/job/2", "title": "Old"},
                {"url": "https://closed.test/job/3", "title": "Closed"},
                {"url": "https://ok.test/job/1", "title": "dup"}]
        client = FirecrawlClient(base_url="http://local:3002", http=FakeHttp(
            {"/v1/search": (200, {"success": True, "data": hits})}))
        pages = {"https://ok.test/job/1": L.FetchResult(200, "https://ok.test/job/1", GOOD),
                 "https://gone.test/job/2": L.FetchResult(404, "https://gone.test/job/2", ""),
                 "https://closed.test/job/3": L.FetchResult(200, "https://closed.test/job/3", GOOD + " This job has expired.")}
        fetcher = mock.Mock(); fetcher.fetch.side_effect = lambda u: pages[u]
        return client, fetcher

    def test_only_live_surfaces_and_every_outcome_has_receipt(self):
        client, fetcher = self.client_and_fetcher()
        res = pipeline.search_and_verify("data engineer", client=client, fetcher=fetcher, receipts=self.log)
        self.assertEqual([i["url"] for i in res["live"]], ["https://ok.test/job/1"])
        self.assertEqual({i["status"] for i in res["rejected"]}, {L.NOT_FOUND, L.EXPIRED})
        self.assertEqual(fetcher.fetch.call_count, 3)  # duplicate URL fetched once
        ok, n, _ = receipts.verify_file(self.log.path)
        self.assertTrue(ok); self.assertEqual(n, 3)
        with open(self.log.path) as fh:
            recs = [json.loads(l) for l in fh]
        live = recs[0]
        self.assertEqual(live["query"], "data engineer")
        self.assertEqual(live["source"], "firecrawl:http://local:3002")
        self.assertEqual(live["content_sha256"], receipts.sha256_text(L._strip_html(GOOD)[0]))
        self.assertEqual(res["live"][0]["receipt_hash"], live["receipt_hash"])

    def test_search_requires_configured_client(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                pipeline.search_and_verify("q", client=FirecrawlClient.from_env(), receipts=self.log)

    def test_write_feed_live_only(self):
        client, fetcher = self.client_and_fetcher()
        res = pipeline.search_and_verify("q", client=client, fetcher=fetcher, receipts=self.log)
        out = os.path.join(self.d, "feed.json")
        pipeline.write_feed(res, out, now="2026-12-11T10:00:00Z")
        with open(out) as fh:
            data = json.load(fh)
        self.assertEqual(data["metrics"]["total"], 1)
        self.assertEqual(data["metrics"]["rejected"], 2)
        self.assertEqual(data["records"][0]["status"], "FEED_LIVE")
        self.assertEqual(data["records"][0]["verified_at"], "2026-12-11")

    def test_verify_url_records_non_live_receipt(self):
        f = mock.Mock(); f.fetch.return_value = L.FetchResult(404, "https://x.test/j", "")
        v, rc = pipeline.verify_url("https://x.test/j", fetcher=f, receipts=self.log, source="t")
        self.assertEqual(rc["status"], L.NOT_FOUND)
        self.assertIsNone(rc["content_sha256"])


class CliTests(unittest.TestCase):
    def test_verify_receipts_exit_codes(self):
        d = tempfile.mkdtemp(); path = os.path.join(d, "r.jsonl")
        receipts.ReceiptLog(path).append(url="u", status="LIVE", source="t")
        self.assertEqual(cli.main(["verify-receipts", path]), 0)
        with open(path, "a") as f:
            f.write("junk\n")
        self.assertEqual(cli.main(["verify-receipts", path]), 1)

    def test_search_without_config_exits_3(self):
        d = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cli.main(["search", "--web", "q", "--receipts", os.path.join(d, "r.jsonl")]), 3)

    def test_check_exit_code_nonzero_when_not_live(self):
        d = tempfile.mkdtemp()
        f = mock.Mock(); f.fetch.return_value = L.FetchResult(404, "https://x.test/j", "")
        with mock.patch.object(L, "check_url_safe", return_value=None), \
             mock.patch.object(pipeline, "make_fetcher", return_value=(f, None)):
            rc = cli.main(["check", "https://x.test/j", "--receipts", os.path.join(d, "r.jsonl")])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
