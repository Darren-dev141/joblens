import unittest
from unittest import mock

from joblens import liveness as L

BODY = "<html><title>Senior Data Engineer - Acme</title><body>" + ("We are hiring a Senior Data Engineer to build pipelines. " * 8) + "<button>Apply</button></body></html>"


class Fake:
    def __init__(self, status=200, final=None, text=BODY, error=None):
        self.r = L.FetchResult(status, final, text, error)
        self.calls = []

    def fetch(self, url):
        self.calls.append(url)
        if self.r.final_url is None:
            self.r.final_url = url
        return self.r


U = "https://boards.example.com/acme/jobs/12345"


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(L, "check_url_safe", return_value=None)
        p.start(); self.addCleanup(p.stop)

    def test_live(self):
        v = L.classify(U, Fake(), expected_title="Senior Data Engineer")
        self.assertEqual(v.status, L.LIVE); self.assertTrue(v.live)
        self.assertEqual(v.title, "Senior Data Engineer - Acme")

    def test_404_and_410(self):
        for code in (404, 410):
            self.assertEqual(L.classify(U, Fake(code, text="")).status, L.NOT_FOUND)

    def test_blocked_is_not_live(self):
        for code in (401, 403, 429):
            self.assertEqual(L.classify(U, Fake(code)).status, L.BLOCKED)

    def test_5xx_error(self):
        self.assertEqual(L.classify(U, Fake(503)).status, L.ERROR)

    def test_network_error(self):
        v = L.classify(U, Fake(None, error="Timeout"))
        self.assertEqual(v.status, L.ERROR)

    def test_closed_marker_even_with_200(self):
        body = BODY + " Sorry, this position has been filled."
        self.assertEqual(L.classify(U, Fake(text=body)).status, L.CLOSED)

    def test_expired_marker(self):
        body = BODY + " This job has expired."
        self.assertEqual(L.classify(U, Fake(text=body)).status, L.EXPIRED)

    def test_greenhouse_error_redirect(self):
        v = L.classify(U, Fake(200, final=U + "?error=true"))
        self.assertEqual(v.status, L.CLOSED)

    def test_redirect_to_generic_careers(self):
        v = L.classify(U, Fake(200, final="https://acme.example.com/careers"))
        self.assertEqual(v.status, L.REDIRECTED_AWAY)

    def test_js_shell_is_unverified_not_live(self):
        v = L.classify(U, Fake(text="<html><script>var a=1</script><div id=root></div></html>"))
        self.assertEqual(v.status, L.UNVERIFIED)

    def test_title_mismatch_unverified(self):
        v = L.classify(U, Fake(), expected_title="Chief Pastry Officer")
        self.assertEqual(v.status, L.UNVERIFIED)

    def test_script_text_does_not_count_as_content(self):
        body = "<script>" + "x" * 5000 + "</script><p>hi</p>"
        self.assertEqual(L.classify(U, Fake(text=body)).status, L.UNVERIFIED)


class SafetyTests(unittest.TestCase):
    def test_rejects_non_http(self):
        self.assertEqual(L.classify("file:///etc/passwd", Fake()).status, L.ERROR)
        self.assertEqual(L.classify("ftp://x.test/a", Fake()).status, L.ERROR)

    def test_rejects_loopback_without_fetching(self):
        f = Fake()
        with mock.patch.dict("os.environ", {"JOBLENS_ALLOW_PRIVATE": "0"}):
            v = L.classify("http://127.0.0.1:8080/job/1", f)
        self.assertEqual(v.status, L.ERROR)
        self.assertEqual(f.calls, [])

    def test_private_allowed_with_env(self):
        with mock.patch.dict("os.environ", {"JOBLENS_ALLOW_PRIVATE": "1"}):
            self.assertIsNone(L.check_url_safe("http://127.0.0.1:8080/x"))


if __name__ == "__main__":
    unittest.main()
