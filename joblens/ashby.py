"""Ashby public posting API verification (stdlib only).

Ashby job pages (jobs.ashbyhq.com/<org>/<job_id>) are JavaScript shells, so plain HTTP cannot tell
whether a posting is open. Ashby publishes every listed posting of a board, with its full
description, at a public, unauthenticated endpoint:

    GET https://api.ashbyhq.com/posting-api/job-board/<org>   ->  {"apiVersion": "1", "jobs": [ {...}, ... ]}

so the gate asks the board instead of the page:

* board answers and the job id is listed          -> LIVE (title, location, work mode, description from JSON)
* board answers and the job id is absent          -> CLOSED (never LIVE, never UNVERIFIED)
* board 404 (unknown org)                         -> NOT_FOUND
* 401/403/429, network failure, 5xx               -> BLOCKED / ERROR (a non-answer, never LIVE)
* unparseable / unexpected JSON, or a job that exists but is unlisted -> falls back to the page path
  (UNVERIFIED), because there is no positive evidence either way.
"""
import json
import re
import urllib.parse

from . import liveness

HOST = "jobs.ashbyhq.com"
API = "https://api.ashbyhq.com/posting-api/job-board/{org}"
_JOB_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_BOLD_PARA = re.compile(r"(?is)<p[^>]*>\s*<(strong|b)>\s*([^<]{2,90}?)\s*</\1>\s*</p>")
_WORKMODE = {"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite"}


def parse_url(url):
    """(org, job_id) for jobs.ashbyhq.com/<org>/<uuid>[/application], else None (board pages are not postings)."""
    p = urllib.parse.urlparse(url)
    if (p.hostname or "").lower() != HOST:
        return None
    parts = [x for x in p.path.split("/") if x]
    if len(parts) >= 2 and _JOB_ID.match(parts[1]):
        return urllib.parse.unquote(parts[0]), parts[1].lower()
    return None


def board_url(org):
    return API.format(org=urllib.parse.quote(org, safe=""))


def description_text(html_desc):
    """Structured text from Ashby's descriptionHtml. Ashby has no heading tags in most postings: sections
    are bold-only paragraphs, so those become Markdown headings the requirement extractor understands."""
    html_desc = _BOLD_PARA.sub(lambda m: f"<h2>{m.group(2)}</h2>", html_desc or "")
    return liveness.structure_text(html_desc)


def location_of(job):
    loc = (job.get("location") or "").strip()
    if not loc:
        addr = ((job.get("address") or {}).get("postalAddress") or {})
        loc = ", ".join(x for x in (addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")) if x)
    return loc or None


def work_mode_of(job):
    mode = _WORKMODE.get(str(job.get("workplaceType") or "").strip().lower())
    if mode is None and job.get("isRemote") is True and not job.get("workplaceType"):
        mode = "remote"
    return mode


def job_text(job):
    """Posting text assembled from the API entry (header lines + structured description)."""
    title, loc = (job.get("title") or "").strip(), location_of(job)
    head = [f"# {title}" if title else ""]
    if loc:
        head.append(loc)
    if job.get("workplaceType"):
        head.append(f"Workplace: {job['workplaceType']}")
    for label, key in (("Department", "department"), ("Team", "team"), ("Employment type", "employmentType")):
        if job.get(key):
            head.append(f"{label}: {job[key]}")
    body = description_text(job.get("descriptionHtml")) or (job.get("descriptionPlain") or "").strip()
    return "\n".join([h for h in head if h] + ([""] if body else []) + ([body] if body else []))


def _fetch_board(org, fetcher, cache):
    """FetchResult for the board API (memoised per `cache` dict so one org is downloaded once per run)."""
    url = board_url(org)

    def download():
        problem = liveness.check_url_safe(url)
        if problem:
            return liveness.FetchResult(None, url, error=problem)
        getter = getattr(fetcher, "fetch_json", None) or fetcher.fetch
        return getter(url)

    ok = lambda r: not r.error and r.status == 200  # never cache failures: the next URL may succeed
    if hasattr(cache, "get_or_fetch"):  # concurrency.SingleFlightCache: one download per org even under threads
        return cache.get_or_fetch(url, download, keep=ok)
    if cache is not None and url in cache:
        return cache[url]
    res = download()
    if cache is not None and ok(res):
        cache[url] = res
    return res


def verify(url, fetcher, cache=None):
    """A Verdict for an Ashby job URL from the board API, or None when this URL is not an Ashby posting
    or the API gave no usable answer (the caller then uses the ordinary page path)."""
    target = parse_url(url)
    if target is None:
        return None
    org, job_id = target
    api = board_url(org)
    base = dict(url=url, final_url=api, employer=org)
    res = _fetch_board(org, fetcher, cache)
    if res.error or res.status is None:
        return liveness.Verdict(status=liveness.ERROR, reason=f"Ashby board API: {res.error or 'no response'}", **base)
    base["http_status"] = res.status
    if res.status in (404, 410):
        return liveness.Verdict(status=liveness.NOT_FOUND, reason=f"Ashby board '{org}' not found (API HTTP {res.status})", **base)
    if res.status in (401, 403, 429):
        return liveness.Verdict(status=liveness.BLOCKED, reason=f"Ashby board API HTTP {res.status}: cannot tell if open", **base)
    if res.status >= 400:
        return liveness.Verdict(status=liveness.ERROR, reason=f"Ashby board API HTTP {res.status}", **base)
    try:
        data = json.loads(res.text)
        jobs = data["jobs"]
        assert isinstance(jobs, list)
    except Exception:
        return None  # not the documented shape (or truncated): no evidence either way
    job = next((j for j in jobs if isinstance(j, dict) and str(j.get("id", "")).lower() == job_id), None)
    if job is None:
        return liveness.Verdict(
            status=liveness.CLOSED,
            reason=f"Ashby board API lists {len(jobs)} postings for '{org}'; job id {job_id} is not among them", **base)
    title = (job.get("title") or "").strip() or None
    if job.get("isListed") is False:
        return liveness.Verdict(status=liveness.UNVERIFIED, reason="Ashby board API: posting exists but is unlisted",
                                title=title, location=location_of(job), **base)
    text = job_text(job)
    plain = re.sub(r"\s+", " ", re.sub(r"(?m)^#+\s*", "", text)).strip()
    return liveness.Verdict(
        status=liveness.LIVE, reason="listed in the Ashby public posting API (job id present)",
        title=title, text=plain, location=location_of(job), structured=text, work_mode=work_mode_of(job), **base)
