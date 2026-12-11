"""v2.3.1: LinkedIn public guest search adapter in scrape. Offline: mocked card HTML, synthetic companies."""
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

from joblens import ledger as ledger_mod, liveness as L, mcp_server, receipts, scrape

CARD = '''<li>
<div class="base-card base-search-card job-search-card" data-entity-urn="urn:li:jobPosting:{id}" data-tracking-id="x==">
<a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/{slug}-{id}?position=1&amp;pageNum=0&amp;refId=abc%3D%3D&amp;trackingId=def%3D%3D">
<span class="sr-only">{title}</span></a>
<div class="base-search-card__info">
<h3 class="base-search-card__title">
{title}
</h3>
<h4 class="base-search-card__subtitle">
<a class="hidden-nested-link" href="https://www.linkedin.com/company/{co}?trk=public_jobs">{company}</a>
</h4>
<div class="base-search-card__metadata">
<span class="job-search-card__location">
{loc}
</span>
<time class="job-search-card__listdate" datetime="{date}">1 week ago</time>
</div></div></div></li>'''


def page(*cards):
    return ("<!DOCTYPE html>\n" + "\n".join(
        CARD.format(id=i, slug="job", title=t, co=c.lower().replace(" ", "-"), company=c, loc=l, date=d)
        for i, t, c, l, d in cards)).encode()


P0 = page((101, "Senior Software Engineer", "Affirm", "Baltimore, MD", "2026-12-01"),
          (102, "Software Engineer, Data &amp; ML", "Capital One", "McLean, VA", "2026-12-09"),
          (103, "Software Engineer", "Acme Inc.", "Remote", "2026-12-10"))


def okh(body):
    return {"status": 200, "headers": {}, "body": body, "error": None}


def err(code):
    return {"status": code, "headers": {}, "body": b"", "error": f"HTTP {code}"}


class FakeLinkedIn:
    def __init__(self, pages, errors=()):
        self.pages, self.errors, self.calls = pages, list(errors), []

    def __call__(self, url, headers=None, **_):
        if "linkedin.com/jobs-guest" not in url:
            return err(404)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        start = int(q.get("start", ["0"])[0])
        self.calls.append((start, dict(q)))
        if self.errors:
            e = self.errors.pop(0)
            if e:
                return err(e)
        return okh(self.pages.get(start, b""))


class LinkedInTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        self.dir = tempfile.mkdtemp()
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(s)

    def test_parse_cards_canonical_urls_and_fields(self):
        rows = scrape.parse_linkedin(P0.decode())
        self.assertEqual([r["url"] for r in rows], [f"https://www.linkedin.com/jobs/view/{i}" for i in (101, 102, 103)])
        self.assertEqual(rows[1]["title"], "Software Engineer, Data & ML")
        self.assertEqual((rows[0]["employer"], rows[0]["location"], rows[0]["posted_at"], rows[0]["job_id"]),
                         ("Affirm", "Baltimore, MD", "2026-12-01", "101"))
        self.assertTrue(rows[2]["remote"])
        self.assertEqual(ledger_mod.canonical_url(rows[0]["url"]), "https://linkedin.com/jobs/view/101")  # ledger form drops www

    def test_pagination_is_serial_paced_and_dedups_repeated_ids(self):
        pages = {0: P0, 10: page((103, "Software Engineer", "Acme Inc.", "Remote", "2026-12-10"),
                                 (104, "Software Engineer II", "Beta", "Columbia, MD", "2026-12-11"))}
        get = FakeLinkedIn(pages)
        r, rows = scrape.src_linkedin("software engineer", "Maryland", False, 50, get, sleep=self.sleep)
        self.assertEqual([c[0] for c in get.calls], [0, 10, 20])  # page 20 empty -> stop
        self.assertEqual(self.sleeps, [scrape.LINKEDIN_PAUSE, scrape.LINKEDIN_PAUSE])
        self.assertEqual([x["job_id"] for x in rows], ["101", "102", "103", "104"])
        self.assertEqual(get.calls[0][1]["location"], ["Maryland"])

    def test_429_backoff_then_success(self):
        get = FakeLinkedIn({0: P0}, errors=[429, 429])
        r, rows = scrape.src_linkedin("software engineer", "Maryland", False, 50, get, pages=1, sleep=self.sleep)
        self.assertEqual(len(rows), 3)
        self.assertEqual(self.sleeps, list(scrape.LINKEDIN_BACKOFF))

    def test_persistent_429_is_rate_limited_and_partial_pages_are_kept(self):
        res = scrape.scrape("software engineer", location="Maryland", sources=["linkedin"],
                            get=FakeLinkedIn({0: b""}, errors=[429, 429, 429]), cache_dir=self.dir)
        self.assertEqual(res["sources"]["linkedin"]["state"], "rate_limited")
        with mock.patch.object(scrape, "LINKEDIN_BACKOFF", (0, 0)), mock.patch.object(scrape, "LINKEDIN_PAUSE", 0):
            get = lambda url, headers=None, **_: okh(P0) if "start=0" in url else err(429)
            res = scrape.scrape("software engineer", location="Maryland", sources=["linkedin"], get=get, cache_dir=self.dir)
        st = res["sources"]["linkedin"]
        self.assertEqual(st["state"], "partial")
        self.assertIn("HTTP 429", st["partial"])
        self.assertEqual(st["raw_rows"], 3)
        self.assertEqual(res["counts"]["working_sources"], 1)

    def test_authwall_is_blocked(self):
        get = FakeLinkedIn({0: b"<html><body>authwall sign in</body></html>"})
        res = scrape.scrape("software engineer", sources=["linkedin"], get=get, cache_dir=self.dir)
        self.assertEqual(res["sources"]["linkedin"]["state"], "blocked")

    def test_remote_location_maps_to_country_and_workplace_filter(self):
        get = FakeLinkedIn({0: P0})
        scrape.src_linkedin("data engineer", "remote", True, 50, get, pages=1, sleep=self.sleep)
        q = get.calls[0][1]
        self.assertEqual((q["location"], q["f_WT"]), (["United States"], ["2"]))

    def test_cross_source_dedup_with_linkedin(self):
        ats = {"jobs": [{"url": "https://jobicy.com/jobs/9", "jobTitle": "Senior Software Engineer", "companyName": "Affirm",
                         "jobGeo": "USA", "pubDate": "2026-12-01T00:00:00+00:00"}]}
        import json

        def get(url, headers=None, **_):
            if "linkedin.com" in url:
                return okh(P0)
            if "jobicy" in url:
                return {"status": 200, "headers": {}, "body": json.dumps(ats).encode(), "error": None}
            return err(404)
        with mock.patch.object(scrape, "LINKEDIN_PAUSE", 0):
            res = scrape.scrape("software engineer", sources=["jobicy", "linkedin"], get=get, cache_dir=self.dir)
        affirm = [r for r in res["rows"] if r["employer"] == "Affirm"]
        self.assertEqual(len(affirm), 1)
        self.assertEqual(affirm[0]["also_on"], ["linkedin"])
        self.assertEqual(res["counts"]["duplicates_removed"], 1)

    def test_local_first_ranking_applied_skip_and_receipts(self):
        led = ledger_mod.Ledger(os.path.join(self.dir, "j.db"))
        self.addCleanup(led.close)
        pid, _ = led.upsert_posting("https://www.linkedin.com/jobs/view/senior-software-engineer-at-affirm-101?trk=x",
                                    employer="Affirm", title="Senior Software Engineer", status="LIVE")
        led.record_application(pid, status="APPLIED")
        log = receipts.ReceiptLog(os.path.join(self.dir, "r.jsonl"))
        with mock.patch.object(scrape, "LINKEDIN_PAUSE", 0):
            res = scrape.scrape("software engineer", location="Maryland", sources=["linkedin"], get=FakeLinkedIn({0: P0}),
                                led=led, receipts=log, cache_dir=self.dir)
        self.assertEqual(res["counts"]["already_applied"], 1)
        self.assertEqual(res["rows"][-1]["location_match"], "remote_eligible")  # the Remote row ranks last
        with mock.patch.object(scrape, "LINKEDIN_PAUSE", 0):
            res2 = scrape.scrape("software engineer", location="Maryland", sources=["linkedin"], get=FakeLinkedIn({0: P0}),
                                 cache_dir=self.dir)
        self.assertEqual([r["location_match"] for r in res2["rows"]], ["exact", "remote_eligible"])  # Baltimore before Remote
        import json
        rec = json.loads(open(log.path).read().splitlines()[-1])
        self.assertEqual((rec["status"], rec["source"]), ("SCRAPE", "scrape:linkedin"))
        self.assertTrue(receipts.verify_file(log.path)[0])

    def test_linkedin_is_a_default_source_and_mcp_lists_it(self):
        self.assertIn("linkedin", scrape.DEFAULT_SOURCES)
        self.assertNotIn("linkedin", scrape.EXCLUDED)
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "joblens_scrape_jobs", "arguments": {"query": "x", "sources": ["linkedin", "indeed"]}}})
        self.assertIn("unknown source", r["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
