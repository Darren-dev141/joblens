"""Live-only URL gate: classify a posting URL before it may be surfaced.

Only status LIVE passes. Everything else is kept out of the feed, and a
non-answer is never promoted to "live": a 200 whose body is empty/script-only,
or that lacks the expected title, is UNVERIFIED, not LIVE.
"""
import html
import ipaddress
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

from . import metadata

LIVE = "LIVE"
NOT_FOUND = "NOT_FOUND"          # 404 / 410
CLOSED = "CLOSED"                # page or redirect says the role is closed/filled
EXPIRED = "EXPIRED"              # page says the posting expired
REDIRECTED_AWAY = "REDIRECTED_AWAY"  # bounced to a generic careers/index page
BLOCKED = "BLOCKED"              # 401/403/429/bot wall: cannot tell
UNVERIFIED = "UNVERIFIED"        # 200 but no positive evidence of this posting
ERROR = "ERROR"                  # network/timeouts/5xx/invalid URL
ALL_STATUSES = (LIVE, NOT_FOUND, CLOSED, EXPIRED, REDIRECTED_AWAY, BLOCKED, UNVERIFIED, ERROR)

EXPIRED_MARKERS = [
    "this job has expired", "this posting has expired", "job posting has expired",
    "posting is expired", "this job posting is no longer active", "listing has expired",
]
CLOSED_MARKERS = [
    "no longer accepting applications", "no longer available", "position has been filled",
    "role has been filled", "this job is closed", "job is closed", "posting has closed",
    "position is closed", "this position is no longer open", "job not found",
    "we couldn't find that job", "the job you are looking for is no longer open",
    "this job is no longer open", "has been closed",
]
USER_AGENT = "JobLens-liveness/2.0 (+https://github.com/Darren-dev141/joblens)"
MAX_BYTES = 1_000_000
MAX_JSON_BYTES = 40_000_000  # public ATS board APIs can be large (one Ashby board is ~15 MB)


@dataclass
class FetchResult:
    status: Optional[int]
    final_url: str
    text: str = ""
    error: Optional[str] = None


@dataclass
class Verdict:
    url: str
    status: str
    reason: str
    http_status: Optional[int] = None
    final_url: Optional[str] = None
    title: Optional[str] = None
    text: str = ""
    location: Optional[str] = None
    employer: Optional[str] = None   # set when the source names it (e.g. the Ashby board slug)
    work_mode: Optional[str] = None  # set when the source states it (e.g. Ashby workplaceType)
    structured: str = ""  # same content with line/bullet/heading structure kept (for requirement extraction)

    @property
    def live(self):
        return self.status == LIVE


def _allow_private():
    return os.environ.get("JOBLENS_ALLOW_PRIVATE") == "1"


def check_url_safe(url):
    """Reject non-http(s) and private/loopback targets (SSRF guard for agent callers)."""
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return "only http(s) URLs with a host are allowed"
    if _allow_private():
        return None
    host = p.hostname
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return None  # let the fetch report the DNS failure
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return f"refusing private/loopback address for {host}"
    return None


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        problem = check_url_safe(newurl)
        if problem:
            raise urllib.error.URLError(f"redirect blocked: {problem}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibFetcher:
    """Dependency-free fetcher (the local fallback when Firecrawl is not configured)."""

    def __init__(self, timeout=15):
        self.timeout = timeout
        self.opener = urllib.request.build_opener(_SafeRedirect)

    def fetch(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                body = r.read(MAX_BYTES).decode(r.headers.get_content_charset() or "utf-8", "replace")
                return FetchResult(r.status, r.geturl(), body)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(MAX_BYTES).decode("utf-8", "replace")
            except Exception:
                body = ""
            return FetchResult(e.code, e.geturl() or url, body)
        except Exception as e:  # URLError, timeout, ssl, ...
            return FetchResult(None, url, error=f"{type(e).__name__}: {e}")


def _fetch_json(self, url, max_bytes=MAX_JSON_BYTES):
    """GET a JSON document (gzip accepted, large body allowed). Same SSRF-checked opener as `fetch`."""
    import gzip
    problem = check_url_safe(url)
    if problem:
        return FetchResult(None, url, error=problem)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               "Accept-Encoding": "gzip"})
    try:
        with self.opener.open(req, timeout=max(self.timeout, 30)) as r:
            raw = r.read(max_bytes + 1)
            if r.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            if len(raw) > max_bytes:
                return FetchResult(None, url, error=f"response larger than {max_bytes} bytes")
            return FetchResult(r.status, r.geturl(), raw.decode(r.headers.get_content_charset() or "utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return FetchResult(e.code, e.geturl() or url, "")
    except Exception as e:
        return FetchResult(None, url, error=f"{type(e).__name__}: {e}")


UrllibFetcher.fetch_json = _fetch_json


def _strip_html(raw):
    """(readable text, title). Entities are unescaped; the title falls back past placeholders (see metadata)."""
    body = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", body)).replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip(), metadata.extract_title(raw)


def structure_text(raw):
    """Readable text that keeps headings and bullets as lines (HTML or Markdown in, text out)."""
    raw = raw or ""
    if "<" in raw and re.search(r"(?i)<(p|div|li|h\d|br|ul|body|html|title)\b", raw):
        raw = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
        raw = re.sub(r"(?is)<h\d[^>]*>(.*?)</h\d>", lambda m: "\n## " + m.group(1) + "\n", raw)
        raw = re.sub(r"(?i)<li[^>]*>", "\n- ", raw)
        raw = re.sub(r"(?i)</?(p|div|ul|ol|tr|section|article)\b[^>]*>|<br\s*/?>", "\n", raw)
        raw = re.sub(r"(?s)<[^>]+>", " ", raw)
        raw = html.unescape(raw)
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in raw.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _generic_path(url):
    path = urllib.parse.urlparse(url).path.strip("/").lower()
    return path in ("", "careers", "jobs", "careers/jobs", "en/careers", "join-us", "open-positions", "positions")


def classify(url, fetcher=None, expected_title=None, min_text_chars=200, board_cache=None):
    """Classify one URL. `fetcher.fetch(url) -> FetchResult` (injectable for tests).

    Ashby job URLs are JS shells, so they are verified against Ashby's public posting API (see
    ashby.py) before the page is looked at; `board_cache` (a dict) shares one board download across URLs."""
    problem = check_url_safe(url)
    if problem:
        return Verdict(url, ERROR, problem)
    fetcher = fetcher or UrllibFetcher()
    from . import ashby  # local import: ashby builds on this module
    v = ashby.verify(url, fetcher, board_cache)
    if v is not None:
        return v
    res = fetcher.fetch(url)
    if res.error or res.status is None:
        return Verdict(url, ERROR, res.error or "no response", final_url=res.final_url)
    base = dict(url=url, http_status=res.status, final_url=res.final_url)
    if res.status in (404, 410):
        return Verdict(status=NOT_FOUND, reason=f"HTTP {res.status}", **base)
    if res.status in (401, 403, 429):
        return Verdict(status=BLOCKED, reason=f"HTTP {res.status}: cannot tell if open", **base)
    if res.status >= 400:
        return Verdict(status=ERROR, reason=f"HTTP {res.status}", **base)
    final = res.final_url or url
    # Greenhouse sends closed jobs to ...?error=true
    if "error=true" in final.lower():
        return Verdict(status=CLOSED, reason="redirected to error page (ATS closed-job redirect)", **base)
    if _generic_path(final) and not _generic_path(url):
        return Verdict(status=REDIRECTED_AWAY, reason=f"redirected to generic page {final}", **base)

    text, title = _strip_html(res.text or "")
    loc = metadata.extract_location(res.text or "")
    low = text.lower()
    for m in EXPIRED_MARKERS:
        if m in low:
            return Verdict(status=EXPIRED, reason=f"page says: '{m}'", title=title, text=text, location=loc, **base)
    for m in CLOSED_MARKERS:
        if m in low:
            return Verdict(status=CLOSED, reason=f"page says: '{m}'", title=title, text=text, location=loc, **base)
    if len(text) < min_text_chars:
        return Verdict(status=UNVERIFIED, reason="200 but page has too little readable text (JS shell?)",
                       title=title, text=text, location=loc, **base)
    if expected_title and _norm(expected_title) not in _norm(text + " " + (title or "")):
        return Verdict(status=UNVERIFIED, reason="200 but expected title not found on page",
                       title=title, text=text, location=loc, **base)
    why = "HTTP 200, no closed/expired markers" + (", title matches" if expected_title else "")
    return Verdict(status=LIVE, reason=why, title=title, text=text, location=loc, structured=structure_text(res.text), **base)
