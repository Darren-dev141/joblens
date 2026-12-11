"""Posting metadata (title, location) from the page itself.

Order of trust for the title: JSON-LD JobPosting.title, then (when <title> is empty, a known
placeholder such as Greenhouse's "page_title", or a "Job Application for X at Y" wrapper) og:title,
<h1>, a Markdown heading, and finally the <title>. Location comes from JSON-LD jobLocation,
a "location" element (Greenhouse job__location, Lever, ...), a "?location=" link, or the short
line right under the <h1>. Everything is HTML-entity-unescaped. Standard library only.
"""
import html
import json
import re
import urllib.parse

PLACEHOLDER_TITLES = frozenset({"page_title", "page title", "title", "untitled", "undefined", "null", "none",
                                "loading", "loading...", "document", "{{title}}"})
_WRAPPER = re.compile(r"^job application for\s+(.+?)\s+at\s+.+$", re.I)


def clean(s):
    """Unescape HTML entities, strip tags, collapse whitespace."""
    if s is None:
        return None
    s = html.unescape(re.sub(r"(?s)<[^>]+>", " ", str(s)))
    return re.sub(r"\s+", " ", s.replace("\u00a0", " ")).strip()


def is_placeholder(title):
    return not title or title.strip().lower() in PLACEHOLDER_TITLES or re.fullmatch(r"[\W_]*", title) is not None


def _jsonld_objects(raw):
    out = []
    for blob in re.findall(r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', raw or ""):
        try:
            data = json.loads(blob.strip())
        except ValueError:
            continue
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, dict):
                out.append(x)
                if "@graph" in x:
                    stack.append(x["@graph"])
    return out


def job_posting(raw):
    """First JSON-LD JobPosting object on the page, or None."""
    for obj in _jsonld_objects(raw):
        t = obj.get("@type")
        if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
            return obj
    return None


def format_location(job):
    """Human location from a JobPosting: 'City, Region, Country' (+ 'Remote' for TELECOMMUTE)."""
    locs = job.get("jobLocation")
    locs = locs if isinstance(locs, list) else [locs] if locs else []
    parts_list = []
    for loc in locs:
        addr = (loc or {}).get("address") if isinstance(loc, dict) else None
        if isinstance(addr, str):
            parts_list.append(clean(addr))
        elif isinstance(addr, dict):
            names = []
            for k in ("addressLocality", "addressRegion", "addressCountry"):
                v = addr.get(k)
                v = v.get("name") if isinstance(v, dict) else v
                v = clean(v) if v else None
                if v and v.lower() not in (n.lower() for n in names):
                    names.append(v)
            if names:
                parts_list.append(", ".join(names))
    text = " / ".join(dict.fromkeys(p for p in parts_list if p))
    if str(job.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        text = f"Remote - {text}" if text else "Remote"
    return text or None


def _first(pattern, raw, flags=re.I | re.S):
    m = re.search(pattern, raw or "", flags)
    return m.group(1) if m else None


def _og_title(raw):
    for pat in (r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']',
                r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']og:title["\']'):
        v = _first(pat, raw)
        if v:
            return clean(v)
    return None


def extract_title(raw):
    base = clean(_first(r"<title[^>]*>(.*?)</title>", raw))
    job = job_posting(raw)
    if job and clean(job.get("title")) and not is_placeholder(clean(job.get("title"))):
        return clean(job["title"])
    wrapped = _WRAPPER.match(base) if base else None
    if base and not is_placeholder(base) and not wrapped:
        return base
    for cand in (_og_title(raw), clean(_first(r"<h1[^>]*>(.*?)</h1>", raw)),
                 clean(_first(r"(?m)^\s*#{1,2}\s+(.+?)\s*$", raw, re.M))):
        if cand and not is_placeholder(cand):
            return cand
    if wrapped:
        return clean(wrapped.group(1))
    return None if is_placeholder(base) else base


def _plausible_location(s):
    return bool(s) and 2 <= len(s) <= 120 and not re.search(r"(?i)\b(apply|filter|search|select a|view all|all locations|see |open positions|not found)\b", s) \
        and not re.search(r"[.!?]\s", s) and not re.search(r"[.!?]$", s)


def extract_location(raw):
    job = job_posting(raw)
    if job:
        loc = format_location(job)
        if loc:
            return loc
    for pat in (r'<(?:div|span|li|p|a)[^>]*class=["\'][^"\']*\b(?:job__location|posting-location|job-location|location)\b[^"\']*["\'][^>]*>(.*?)</(?:div|span|li|p|a)>',
                r'data-qa=["\']posting-location["\'][^>]*>(.*?)</'):
        for m in re.finditer(pat, raw or "", re.I | re.S):
            v = clean(m.group(1))
            if _plausible_location(v):
                return v
    m = re.search(r'href=["\'][^"\']*[?&]location=([^"&\']+)', raw or "", re.I)
    if m:
        v = clean(urllib.parse.unquote_plus(m.group(1)))
        if _plausible_location(v):
            return v
    m = re.search(r"(?is)</h1>(.{0,600})", raw or "")
    if m:  # the short line right under the title (Databricks-style / plain pages)
        seg = re.sub(r"(?is)<(button|svg|script|style|a)\b.*?</\1>", " ", m.group(1))
        seg = re.sub(r"(?is)<p>.*?</p>", " ", seg)
        for piece in re.split(r"(?s)<[^>]+>", seg):
            v = clean(piece)
            if v:
                return v if _plausible_location(v) and len(v) <= 80 and len(v.split()) <= 9 else None
    return None


def extract(raw):
    """{'title': ..., 'location': ...} (either may be None)."""
    return {"title": extract_title(raw), "location": extract_location(raw)}


def strip_site_suffix(title, employer):
    """Drop a trailing site/brand suffix such as ' - Careers at Acme' or ' | Acme Jobs' when it names the
    employer; the rest of the title is returned unchanged. No employer or no match leaves the title alone."""
    if not title or not employer:
        return title
    emp = re.escape(re.sub(r"[-_]+", " ", employer.strip())).replace(r"\ ", r"[\s-]*")
    pat = re.compile(r"\s*[-|–—:·•]\s*(?:careers?\s+(?:at|@)\s+|jobs?\s+(?:at|@)\s+)?" + emp + r"(?:\s+(?:careers?|jobs))?\s*$", re.I)
    out = pat.sub("", title).strip()
    return out if len(out) >= 3 else title
