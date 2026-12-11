import json
import os
import tempfile
import unittest

from joblens import receipts


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "r.jsonl")
        self.log = receipts.ReceiptLog(self.path)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def write(self, text, mode="w"):
        with open(self.path, mode) as f:
            f.write(text)

    def add(self, url="https://x.test/a", status="LIVE"):
        return self.log.append(url=url, status=status, source="test", query="q",
                               content_hash=receipts.sha256_text("body"), now="2026-12-11T00:00:00Z")

    def test_fields_and_hash(self):
        r = self.add()
        for k in ("ts", "url", "source", "query", "status", "content_sha256", "prev", "receipt_hash"):
            self.assertIn(k, r)
        self.assertEqual(r["content_sha256"], receipts.sha256_text("body"))
        self.assertEqual(len(r["receipt_hash"]), 64)
        self.assertEqual(r["prev"], receipts.GENESIS)

    def test_chain_valid_and_persists_across_instances(self):
        self.add()
        receipts.ReceiptLog(self.path).append(url="u2", status="CLOSED", source="t")
        ok, n, errs = receipts.verify_file(self.path)
        self.assertEqual((ok, n, errs), (True, 2, []))

    def test_tampered_content_detected(self):
        self.add(); self.add("https://x.test/b")
        lines = self.read().splitlines()
        rec = json.loads(lines[0]); rec["status"] = "CLOSED"
        lines[0] = json.dumps(rec)
        self.write("\n".join(lines) + "\n")
        ok, _, errs = receipts.verify_file(self.path)
        self.assertFalse(ok)
        self.assertTrue(any("line 1" in e for e in errs))

    def test_deleted_line_detected(self):
        for i in range(3):
            self.add(f"https://x.test/{i}")
        lines = self.read().splitlines()
        self.write(lines[0] + "\n" + lines[2] + "\n")
        ok, _, errs = receipts.verify_file(self.path)
        self.assertFalse(ok)
        self.assertTrue(any("chain broken" in e for e in errs))

    def test_garbage_line_reported(self):
        self.add()
        self.write("not json\n", "a")
        ok, _, errs = receipts.verify_file(self.path)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
