"""v2.1.1 regression tests, gap 4: title/location metadata (offline, synthetic pages)."""
import unittest

from joblens import liveness, metadata


class FakeFetcher:
    def __init__(self, html, status=200, final_url=None):
        self.html, self.status, self.final_url = html, status, final_url

    def fetch(self, url):
        return liveness.FetchResult(status=self.status, final_url=self.final_url or url, text=self.html)


# ---------------------------------------------------------------- gap 4: metadata
GH_PLACEHOLDER = """<html><head><title>page_title</title>
<meta property="og:title" content="Staff Engineer, Platform &amp; Data"></head>
<body><h1 class="section-header">Staff Engineer, Platform &amp; Data</h1>
<div class="job__location"><div>Remote - USA</div></div>
<div class="job__description"><p>%s</p></div></body></html>""" % ("We build useful software. " * 20)

GH_WRAPPED = """<html><head><title>Job Application for Data Analyst at Example Co</title>
<meta property="og:title" content="Data Analyst"></head><body><h1>Data Analyst</h1>
<div class="job__location">New York, NY</div><p>%s</p></body></html>""" % ("Analyse data daily. " * 20)

JSONLD = """<html><head><title>x</title><script type="application/ld+json">
{"@context":"https://schema.org","@type":"JobPosting","title":"Backend Engineer &amp; SRE",
 "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress","addressLocality":"Austin",
 "addressRegion":"TX","addressCountry":"US"}}}</script></head><body><p>%s</p></body></html>""" % ("Build backends. " * 30)

JSONLD_REMOTE = """<html><head><script type="application/ld+json">
{"@type":"JobPosting","title":"Analyst","jobLocationType":"TELECOMMUTE",
 "applicantLocationRequirements":{"@type":"Country","name":"USA"}}</script></head><body><p>%s</p></body></html>""" % ("Analyse. " * 40)


class MetadataTests(unittest.TestCase):
    def test_placeholder_title_never_kept(self):
        t = metadata.extract_title(GH_PLACEHOLDER)
        self.assertEqual(t, "Staff Engineer, Platform & Data")
        self.assertNotEqual(t.lower(), "page_title")

    def test_placeholder_without_any_fallback_is_none_not_placeholder(self):
        self.assertIsNone(metadata.extract_title("<html><head><title>page_title</title></head><body>x</body></html>"))

    def test_application_wrapper_unwrapped(self):
        self.assertEqual(metadata.extract_title(GH_WRAPPED), "Data Analyst")

    def test_jsonld_title_and_entities(self):
        self.assertEqual(metadata.extract_title(JSONLD), "Backend Engineer & SRE")

    def test_entities_unescaped_in_title_and_text(self):
        v = liveness.classify("https://boards.example.test/j/1", fetcher=FakeFetcher(GH_PLACEHOLDER))
        self.assertEqual(v.status, liveness.LIVE)
        self.assertNotIn("&amp;", v.title)
        self.assertNotIn("&amp;", v.text)
        self.assertEqual(v.title, "Staff Engineer, Platform & Data")

    def test_location_greenhouse_html(self):
        self.assertEqual(metadata.extract_location(GH_PLACEHOLDER), "Remote - USA")
        self.assertEqual(metadata.extract_location(GH_WRAPPED), "New York, NY")

    def test_location_jsonld_address(self):
        self.assertEqual(metadata.extract_location(JSONLD), "Austin, TX, US")

    def test_location_jsonld_telecommute(self):
        self.assertIn("Remote", metadata.extract_location(JSONLD_REMOTE))

    def test_no_location_stays_none(self):
        self.assertIsNone(metadata.extract_location("<html><body><h1>We can't seem to find the page you're looking for.</h1></body></html>"))
        self.assertIsNone(metadata.extract_location("<html><body><h1>Job</h1><p>See open positions</p></body></html>"))

    def test_site_suffix_stripped_when_it_names_the_employer(self):
        f = metadata.strip_site_suffix
        self.assertEqual(f("Data Engineer - Careers at Acme", "acme"), "Data Engineer")
        self.assertEqual(f("Data Engineer - Acme", "acme"), "Data Engineer")
        self.assertEqual(f("Data Engineer | Acme Jobs", "acme"), "Data Engineer")
        self.assertEqual(f("Data Engineer - Careers at Other", "acme"), "Data Engineer - Careers at Other")
        self.assertEqual(f("Acme", "acme"), "Acme")
        self.assertEqual(f("Data Engineer", None), "Data Engineer")

    def test_verdict_carries_location(self):
        v = liveness.classify("https://boards.example.test/j/2", fetcher=FakeFetcher(JSONLD))
        self.assertEqual(v.location, "Austin, TX, US")


if __name__ == "__main__":
    unittest.main()
