import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from joblens import liveness as L, mcp_server as M

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOD = "<title>Data Engineer</title>" + "Join us as a Data Engineer building pipelines. " * 10


class HandleTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        env = mock.patch.dict(os.environ, {"JOBLENS_RECEIPTS": os.path.join(d, "r.jsonl")})
        env.start(); self.addCleanup(env.stop)
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start(); self.addCleanup(p.stop)

    def rpc(self, method, params=None, fetcher=None, mid=1):
        return M.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, fetcher=fetcher)

    def test_initialize_and_list(self):
        r = self.rpc("initialize")
        self.assertEqual(r["result"]["serverInfo"]["name"], "joblens")
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"joblens_check_url", "joblens_search", "joblens_verify_receipts",
                                 "joblens_ingest_and_verify", "joblens_preflight", "joblens_score",
                                 "joblens_ledger_status", "joblens_discover_boards", "joblens_search_discovered",
                             "joblens_tailor", "joblens_prep_apply", "joblens_scrape_jobs"})

    def test_notification_gets_no_response(self):
        self.assertIsNone(M.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_unknown_method(self):
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)

    def test_check_url_then_verify_receipts(self):
        f = mock.Mock(); f.fetch.return_value = L.FetchResult(200, "https://a.test/j", GOOD)
        r = self.rpc("tools/call", {"name": "joblens_check_url", "arguments": {"url": "https://a.test/j"}}, fetcher=f)
        out = json.loads(r["result"]["content"][0]["text"])
        self.assertTrue(out["live"]); self.assertEqual(out["status"], "LIVE")
        v = self.rpc("tools/call", {"name": "joblens_verify_receipts", "arguments": {}})
        self.assertEqual(json.loads(v["result"]["content"][0]["text"]), {"ok": True, "receipts": 1, "errors": []})

    def test_not_live_reported(self):
        f = mock.Mock(); f.fetch.return_value = L.FetchResult(404, "https://a.test/j", "")
        r = self.rpc("tools/call", {"name": "joblens_check_url", "arguments": {"url": "https://a.test/j"}}, fetcher=f)
        self.assertFalse(json.loads(r["result"]["content"][0]["text"])["live"])

    def test_unknown_tool_and_missing_arg(self):
        self.assertIn("error", self.rpc("tools/call", {"name": "bogus"}))
        self.assertIn("error", self.rpc("tools/call", {"name": "joblens_check_url", "arguments": {}}))

    def test_search_unconfigured_is_tool_error_not_crash(self):
        with mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": "", "FIRECRAWL_BASE_URL": ""}):
            r = self.rpc("tools/call", {"name": "joblens_search", "arguments": {"query": "q"}})
        self.assertTrue(r["result"]["isError"])

    def test_serve_parse_error(self):
        out = io.StringIO()
        M.serve(io.StringIO("{bad\n"), out)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], -32700)


class SubprocessTest(unittest.TestCase):
    def test_stdio_roundtrip(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        p = subprocess.run([sys.executable, "-m", "joblens", "mcp"], cwd=ROOT, text=True, timeout=20,
                           input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True)
        lines = [json.loads(l) for l in p.stdout.splitlines()]
        self.assertEqual([l["id"] for l in lines], [1, 2])
        self.assertEqual(len(lines[1]["result"]["tools"]), 12)


if __name__ == "__main__":
    unittest.main()
