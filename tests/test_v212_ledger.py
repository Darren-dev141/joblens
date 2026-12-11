"""v2.1.2: a stored CLOSED is not overwritten by a transient ERROR / BLOCKED / UNVERIFIED (offline)."""
import os
import tempfile
import unittest

from joblens import ledger as LG


class LedgerStickyTests(unittest.TestCase):
    def setUp(self):
        self.led = LG.Ledger(os.path.join(tempfile.mkdtemp(), "jobs.db"))
        self.addCleanup(self.led.close)
        self.url = "https://jobs.lever.co/acme/1"

    def status(self):
        return self.led.get_posting(self.url)["status"]

    def test_closed_is_not_overwritten_by_non_answers(self):
        self.led.upsert_posting(self.url, status="CLOSED", verified=True, raw={"live_reason": "page says closed"}, now="2026-12-01T00:00:00Z")
        for s in ("ERROR", "BLOCKED", "UNVERIFIED"):
            self.led.upsert_posting(self.url, status=s, verified=True, raw={"live_reason": "boom"}, now="2026-12-02T00:00:00Z")
            self.assertEqual(self.status(), "CLOSED", s)
        row = self.led.get_posting(self.url)
        self.assertEqual(row["last_verified_at"], "2026-12-01T00:00:00Z")   # a failed check is not a verification
        self.assertEqual(row["raw"]["live_reason"], "page says closed")      # closing evidence is kept

    def test_every_dead_state_is_sticky_through_non_answers(self):
        for dead in ("EXPIRED", "NOT_FOUND", "REDIRECTED_AWAY"):
            self.led.upsert_posting(self.url, status=dead)
            self.led.upsert_posting(self.url, status="ERROR")
            self.assertEqual(self.status(), dead)

    def test_definite_answers_still_replace_closed(self):
        self.led.upsert_posting(self.url, status="CLOSED")
        self.led.upsert_posting(self.url, status="LIVE", verified=True)
        self.assertEqual(self.status(), "LIVE")
        self.led.upsert_posting(self.url, status="CLOSED")
        self.led.upsert_posting(self.url, status="NOT_FOUND")
        self.assertEqual(self.status(), "NOT_FOUND")

    def test_live_can_still_become_error(self):
        self.led.upsert_posting(self.url, status="LIVE")
        self.led.upsert_posting(self.url, status="ERROR")
        self.assertEqual(self.status(), "ERROR")

    def test_other_fields_still_update_while_closed_holds(self):
        self.led.upsert_posting(self.url, status="CLOSED", title="Old")
        self.led.upsert_posting(self.url, status="ERROR", title="New")
        row = self.led.get_posting(self.url)
        self.assertEqual((row["status"], row["title"]), ("CLOSED", "New"))


if __name__ == "__main__":
    unittest.main()
