"""Keyword + location job scraping across public job boards (stdlib only, clean-room).

Sources are public, unauthenticated JSON APIs that publish jobs for reuse (Remotive, Remote OK, Arbeitnow,
Jobicy, Himalayas), the monthly Hacker News "Who is hiring?" thread via the public Algolia API, and the
local discovery index of 7 ATS systems (`ats_index`, built by `joblens discover`). Each source runs in
its own worker; a blocked / rate-limited / broken source becomes a per-source status, never a crash.

v2.3.1 adds LinkedIn's unauthenticated public guest search, at the owner's request. Note that LinkedIn's
robots.txt disallows /jobs-guest/ and its User Agreement prohibits scraping, so the adapter is paced
(one request at a time, a pause between pages, two retries with backoff on 429) and can be left out with
--sources. Still not included: Indeed (bot wall: 403 from a plain client) and USAJOBS (needs an API key). Sources that ask for attribution keep `source` and the source URL on every row.

Rows are normalized to {url, title, employer, location, source, posted_at, snippet, remote}, deduplicated
across boards by canonical URL and then by (employer, title) with a small fuzzy match, and roles the
ledger says you already applied to are dropped. Every source writes one hash-chained SCRAPE receipt.
"""
import difflib
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import discover, ledger as ledger_mod

SCRAPE = "SCRAPE"
SOURCE_POLICY = {
    "remotive": "public API (https://remotive.com/api); credit Remotive and link back; poll sparingly (cached 6 h)",
    "remoteok": "public API (https://remoteok.com/api); credit Remote OK and link back",
    "arbeitnow": "public job-board API (https://www.arbeitnow.com/api/job-board-api)",
    "jobicy": "public API (https://jobicy.com/api/v2/remote-jobs); credit Jobicy and link back",
    "himalayas": "public API (https://himalayas.app/jobs/api/search)",
    "hn": "Hacker News 'Who is hiring?' via the public Algolia HN API",
    "ats_index": "local discovery index (Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable, Workday)",
    "linkedin": "LinkedIn unauthenticated public guest search; robots.txt disallows /jobs-guest/ and the User "
                "Agreement prohibits scraping: paced, rate-limited, exclude with --sources if undesired",
}
EXCLUDED = {
    "indeed": "403 bot wall for a plain HTTP client",
    "usajobs": "requires an API key (401 without one)",
    "glassdoor": "no public unauthenticated jobs API",
}
DEFAULT_SOURCES = ("remotive", "remoteok", "arbeitnow", "jobicy", "himalayas", "hn", "ats_index", "linkedin")
CACHE_TTL = {"remotive": 6 * 3600}
_STATES = {"alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
           "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
           "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
           "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
           "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
           "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc",
           "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
           "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
           "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
           "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc"}
_US = ("united states", "usa", "u.s.", "us", "america", "north america", "americas")
_ANYWHERE = ("worldwide", "anywhere", "global", "earth")
_TAG = re.compile(r"<[^>]+>")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(s):
    return discover._plain(s)


def _iso(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        return datetime.fromtimestamp(int(v), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(v)


def row(url, title, employer, location, source, posted_at=None, snippet="", remote=None):
    return {"url": url, "title": _plain(title), "employer": _plain(employer), "location": _plain(location or ""),
            "source": source, "posted_at": _iso(posted_at), "snippet": discover._snippet(snippet),
            "remote": bool(remote) if remote is not None else _looks_remote(location)}


def _looks_remote(loc):
    low = (loc or "").lower()
    return any(w in low for w in ("remote", "anywhere", "worldwide"))


# ------------------------------------------------------------------ matching

def _tokens(s):
    return [t for t in re.findall(r"[a-z0-9+#]+", (s or "").lower()) if t]


def matches_query(r, query):
    toks = _tokens(query)
    hay = " " + " ".join(_tokens(r["title"])) + " "
    return all(f" {t} " in hay or (len(t) > 3 and f" {t}" in hay) for t in toks)


def location_kind(r, location):
    """'exact' when the row's own location names the place, 'remote_eligible' when it only qualifies as a
    remote role open to that country, None when it does not match."""
    if not location or location.strip().lower() in ("remote", "anywhere"):
        return "exact" if matches_location(r, location) else None
    if not matches_location(r, location):
        return None
    probe = dict(r, remote=False)
    return "exact" if matches_location(probe, location) else "remote_eligible"


def matches_location(r, location, remote=False):
    """True if the row fits `location` (city / state / country / 'remote'). Remote roles open to the
    location's country (or worldwide) count for a state or country search."""
    loc = (r["location"] or "").lower()
    padded = " " + re.sub(r"[^a-z0-9.]+", " ", loc) + " "
    if remote and not r["remote"]:
        return False
    if not location:
        return True
    want = location.strip().lower()
    if want in ("remote", "anywhere"):
        return r["remote"]
    is_us = want in _US or want in _STATES or want in _STATES.values()
    if want in loc:
        return True
    if want in _STATES and (f" {_STATES[want]} " in padded or re.search(rf",\s*{_STATES[want]}\b", loc)):
        return True
    if want in _US and (any(f" {u} " in padded for u in _US) or any(f" {c} " in padded for c in _STATES.values())
                        or any(s in loc for s in _STATES)):
        return True
    if r["remote"] and is_us:
        return (not loc.strip() or any(a in loc for a in _ANYWHERE) or any(f" {u} " in padded for u in _US)
                or loc.strip() in ("remote",))
    return False


# ------------------------------------------------------------------ sources

LINKEDIN_GUEST = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LINKEDIN_PAGE = 10          # cards per page
LINKEDIN_MAX_PAGES = 5      # up to 50 cards per query
LINKEDIN_PAUSE = 1.0        # seconds between pages (serial, polite)
LINKEDIN_BACKOFF = (2.0, 6.0)  # waits before each retry of a 429
_LI_CARD = re.compile(r'data-entity-urn="urn:li:jobPosting:(\d+)"(.*?)(?=data-entity-urn="urn:li:jobPosting:|\Z)', re.S)


def _li_field(block, pattern):
    m = re.search(pattern, block, re.S)
    return html.unescape(_TAG.sub(" ", m.group(1))).strip() if m else ""


def parse_linkedin(page_html):
    """Parse one guest-search page into rows; URLs are canonical https://www.linkedin.com/jobs/view/<job_id>."""
    out = []
    for job_id, block in _LI_CARD.findall(page_html or ""):
        title = _li_field(block, r'base-search-card__title[^>]*>(.*?)</h3>') or _li_field(block, r'<span class="sr-only">(.*?)</span>')
        company = _li_field(block, r'base-search-card__subtitle[^>]*>(.*?)</h4>')
        loc = _li_field(block, r'job-search-card__location[^>]*>(.*?)</span>')
        m = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        if not title:
            continue
        r = row(f"https://www.linkedin.com/jobs/view/{job_id}", title, company, loc, "linkedin", m.group(1) if m else None, "",
                "remote" in f"{title} {loc}".lower())
        r["job_id"] = job_id
        out.append(r)
    return out


def _li_get(get, url, sleep):
    for wait in (0,) + LINKEDIN_BACKOFF:
        if wait:
            sleep(wait)
        r = get(url, {"Accept": "text/html"})
        if r.get("status") != 429:
            return r
    return r


def src_linkedin(q, loc, remote, limit, get, pages=LINKEDIN_MAX_PAGES, sleep=time.sleep, **_):
    out, seen, last = [], set(), None
    params = {"keywords": q, "start": 0}
    if loc:
        params["location"] = "United States" if loc.strip().lower() in ("remote", "anywhere") else loc
    if remote:
        params["f_WT"] = "2"
    for page in range(pages):
        params["start"] = page * LINKEDIN_PAGE
        if page:
            sleep(LINKEDIN_PAUSE)
        r = _li_get(get, LINKEDIN_GUEST + "?" + urllib.parse.urlencode(params), sleep)
        if r.get("error") or r.get("status") != 200:
            if out:  # keep what earlier pages returned; report the cut-off
                return {"status": r.get("status"), "error": None,
                        "partial": f"stopped at page {page + 1}: {r.get('error') or r.get('status')}"}, out
            return r, []
        last = r
        body = r.get("body") or b""
        cards = parse_linkedin(body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body))
        if re.search(r'authwall|checkpoint/challenge', body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)) and not cards:
            return {"status": 403, "error": "LinkedIn returned a login / challenge wall"}, []
        new = [c for c in cards if c["job_id"] not in seen]
        seen.update(c["job_id"] for c in new)
        out += new
        if not new:
            break
    return last, out


def _get_json(get, url, cache=None, ttl=0):
    if cache and ttl:
        hit = cache.get(url, ttl)
        if hit is not None:
            return {"status": 200, "body": hit, "error": None, "cached": True}
    r = get(url, {})
    if r.get("error") or r.get("status") != 200:
        return r
    try:
        body = json.loads(r["body"])
    except ValueError as e:
        return {"status": r["status"], "error": f"bad json: {e}"}
    if cache and ttl:
        cache.put(url, body)
    return {"status": 200, "body": body, "error": None, "cached": False}


def src_remotive(q, loc, remote, limit, get, cache=None, **_):
    r = _get_json(get, "https://remotive.com/api/remote-jobs?" + urllib.parse.urlencode({"search": q, "limit": 200}),
                  cache, CACHE_TTL["remotive"])
    if r.get("error"):
        return r, []
    return r, [row(j.get("url"), j.get("title"), j.get("company_name"), j.get("candidate_required_location") or "Remote",
                   "remotive", j.get("publication_date"), j.get("description"), True) for j in r["body"].get("jobs") or []]


def src_remoteok(q, loc, remote, limit, get, **_):
    r = _get_json(get, "https://remoteok.com/api")
    if r.get("error"):
        return r, []
    jobs = [j for j in r["body"] if isinstance(j, dict) and j.get("id")]
    return r, [row(j.get("url"), j.get("position"), j.get("company"), j.get("location") or "Remote", "remoteok",
                   j.get("epoch") or j.get("date"), j.get("description"), True) for j in jobs]


def src_arbeitnow(q, loc, remote, limit, get, pages=3, **_):
    out, last = [], None
    for page in range(1, pages + 1):
        r = _get_json(get, f"https://www.arbeitnow.com/api/job-board-api?page={page}")
        if r.get("error"):
            if out:
                break
            return r, []
        last = r
        data = r["body"].get("data") or []
        out += [row(j.get("url"), j.get("title"), j.get("company_name"), j.get("location"), "arbeitnow",
                    j.get("created_at"), j.get("description"), j.get("remote")) for j in data]
        if not data:
            break
    return last, out


def src_jobicy(q, loc, remote, limit, get, **_):
    params = {"count": 100, "tag": q}
    if loc and (loc.lower() in _US or loc.lower() in _STATES):
        params["geo"] = "usa"
    r = _get_json(get, "https://jobicy.com/api/v2/remote-jobs?" + urllib.parse.urlencode(params))
    if r.get("error"):
        return r, []
    return r, [row(j.get("url"), j.get("jobTitle"), j.get("companyName"), j.get("jobGeo") or "Remote", "jobicy",
                   j.get("pubDate"), j.get("jobExcerpt"), True) for j in r["body"].get("jobs") or []]


def src_himalayas(q, loc, remote, limit, get, pages=3, **_):
    out, last = [], None
    for page in range(1, pages + 1):
        r = _get_json(get, "https://himalayas.app/jobs/api/search?" + urllib.parse.urlencode({"q": q, "page": page}))
        if r.get("error"):
            if out:
                break
            return r, []
        last = r
        jobs = r["body"].get("jobs") or []
        out += [row(j.get("applicationLink") or j.get("guid"), j.get("title"), j.get("companyName"),
                    ", ".join(j.get("locationRestrictions") or []) or "Remote", "himalayas", j.get("pubDate"),
                    j.get("excerpt"), True) for j in jobs]
        if len(jobs) < 20:
            break
    return last, out


def _hn_parse(hit, q):
    text = _plain((hit.get("comment_text") or "").replace("<p>", "\n"))
    first = text.split("\n", 1)[0][:400]
    parts = [p.strip() for p in first.split("|") if p.strip()]
    if len(parts) < 2 or re.match(r"\s*seeking\b", parts[0], re.I):  # job seekers post in the thread too
        return None
    toks = _tokens(q)
    title = next((p for p in parts[1:] if all(t in p.lower() for t in toks)), None) or \
        next((p for p in parts[1:] if re.search(r"engineer|developer|scientist|designer|manager|analyst|lead", p, re.I)), parts[1])
    if len(title) > 120 or len(parts[0]) > 80:  # free text, not a "Company | Role | Place" header
        return None
    location = next((p for p in parts[1:] if p is not title and re.search(
        r"remote|onsite|on-site|hybrid|,|\b(?:sf|nyc|usa|us|uk|eu)\b", p, re.I)), "")
    return row(f"https://news.ycombinator.com/item?id={hit['objectID']}", title, re.sub(r"\(.*?\)", "", parts[0]).strip(),
               location, "hn", hit.get("created_at"), text[len(first):], None)


def src_hn(q, loc, remote, limit, get, **_):
    s = _get_json(get, "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=5")
    if s.get("error"):
        return s, []
    story = next((h for h in s["body"].get("hits") or [] if "who is hiring" in (h.get("title") or "").lower()), None)
    if not story:
        return {"status": 200, "error": "no 'Who is hiring?' thread found"}, []
    r = _get_json(get, "https://hn.algolia.com/api/v1/search?" + urllib.parse.urlencode(
        {"tags": f"comment,story_{story['objectID']}", "query": q, "hitsPerPage": 200}))
    if r.get("error"):
        return r, []
    hits = [h for h in r["body"].get("hits") or [] if str(h.get("parent_id")) == str(story["objectID"])]
    return r, [x for x in (_hn_parse(h, q) for h in hits) if x]


def src_ats_index(q, loc, remote, limit, get, index_path=None, **_):
    path = index_path or os.environ.get("JOBLENS_INDEX") or discover.DEFAULT_INDEX
    if not os.path.exists(path):
        return {"status": None, "error": f"no discovery index at {path} (run `joblens discover`)"}, []
    ix = discover.Index(path)
    try:
        res = discover.search(ix, q, limit=max(limit * 20, 200))
    finally:
        ix.close()
    return {"status": 200, "error": None}, [row(h["url"], h["title"], h["employer"], h["location"], f"ats_index:{h['ats']}",
                                                h["updated_at"], h["snippet"]) for h in res["hits"]]


SOURCES = {"remotive": src_remotive, "remoteok": src_remoteok, "arbeitnow": src_arbeitnow, "jobicy": src_jobicy,
           "himalayas": src_himalayas, "hn": src_hn, "ats_index": src_ats_index, "linkedin": src_linkedin}


class DiskCache:
    """Tiny JSON cache for sources that ask to be polled sparingly."""

    def __init__(self, path):
        self.path = path

    def _file(self, url):
        return os.path.join(self.path, hashlib.sha256(url.encode()).hexdigest() + ".json")

    def get(self, url, ttl):
        try:
            with open(self._file(url), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return None
        return d["body"] if time.time() - d["ts"] < ttl else None

    def put(self, url, body):
        os.makedirs(self.path, exist_ok=True)
        with open(self._file(url), "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "body": body}, f)


# ------------------------------------------------------------------ dedup

_SUFFIX = re.compile(r"\b(inc|llc|ltd|limited|gmbh|corp|corporation|co|company|plc|ag|sa|bv|technologies|labs)\b\.?")


def norm_employer(s):
    s = re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())
    return re.sub(r"\s+", " ", _SUFFIX.sub(" ", s)).strip()


def norm_title(s):
    s = (s or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(sr)\b\.?", "senior", s)
    s = re.sub(r"\b(jr)\b\.?", "junior", s)
    s = re.sub(r"[^a-z0-9+# ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def dedupe(rows, fuzzy=0.92):
    """Collapse cross-board duplicates: same canonical URL, or same employer with an equal / near-equal
    title (difflib ratio >= `fuzzy`). The first row wins; `also_on` lists the other sources."""
    kept, by_url, by_emp = [], {}, {}
    dup = 0
    for r in rows:
        if not r.get("url") or not r.get("title"):
            continue
        cu = ledger_mod.canonical_url(r["url"])
        hit = by_url.get(cu)
        if hit is None:
            e, t = norm_employer(r["employer"]), norm_title(r["title"])
            for k in by_emp.get(e, []) if e else []:
                kt = norm_title(k["title"])
                if kt == t or difflib.SequenceMatcher(None, kt, t).ratio() >= fuzzy:
                    hit = k
                    break
        if hit is not None:
            dup += 1
            if r["source"] != hit["source"] and r["source"] not in hit["also_on"]:
                hit["also_on"].append(r["source"])
            continue
        r = dict(r, canonical_url=cu, also_on=[])
        kept.append(r)
        by_url[cu] = r
        by_emp.setdefault(norm_employer(r["employer"]), []).append(r)
    return kept, dup


# ------------------------------------------------------------------ run

def scrape(query, *, location=None, remote=False, sources=DEFAULT_SOURCES, limit=50, workers=8, get=None,
           led=None, lane=None, receipts=None, index_path=None, cache_dir=None, now=None):
    """Run every source concurrently, then filter, dedup and skip applied roles in one thread.
    Returns {query, location, sources: {name: status}, rows, counts, wall_s}."""
    get = get or discover.http_get
    unknown = [s for s in sources if s not in SOURCES]
    if unknown:
        raise ValueError(f"unknown source(s) {unknown}; choose from {sorted(SOURCES)} "
                         f"(not offered: {', '.join(f'{k}: {v}' for k, v in EXCLUDED.items())})")
    cache = DiskCache(cache_dir or os.environ.get("JOBLENS_SCRAPE_CACHE") or ".joblens-cache/scrape")
    t0 = time.perf_counter()

    def run(name):
        s0 = time.perf_counter()
        try:
            r, rows = SOURCES[name](query, location, remote, limit, get, cache=cache, index_path=index_path)
        except Exception as e:  # one broken source never sinks the run
            r, rows = {"status": None, "error": f"{type(e).__name__}: {e}"}, []
        code = r.get("status") if r else None
        err = r.get("error") if r else "no response"
        state = ("partial" if not err and r and r.get("partial") else "ok" if not err else "blocked" if code in (401, 403) else "rate_limited" if code == 429
                 else "error")
        return name, {"state": state, "http_status": code, "error": err, "cached": bool(r and r.get("cached")), "partial": r.get("partial") if r else None,
                      "raw_rows": len(rows), "ms": round((time.perf_counter() - s0) * 1000, 1)}, rows

    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(sources)))) as pool:
        results = list(pool.map(run, sources))  # source order is deterministic

    statuses, matched = {}, []
    for name, st, rows in results:
        m = [r for r in rows if r.get("url") and matches_query(r, query) and matches_location(r, location, remote)]
        st["matched"] = len(m)
        statuses[name] = st
        matched += m
    kept, dups = dedupe(matched)
    for r in kept:
        r["location_match"] = location_kind(r, location)
    kept.sort(key=lambda r: r["location_match"] != "exact")  # stable: on-location roles first, then remote-eligible
    applied = 0
    if led is not None:
        out = []
        for r in kept:
            p = led.get_posting(r["url"]) or led.find_duplicate(r["employer"], r["title"], r["location"])
            if p and led.is_handled(p["id"], lane):
                applied += 1
                continue
            out.append(r)
        kept = out
    kept = kept[:limit] if limit else kept
    if receipts is not None:
        for name, st, rows in results:
            rc = receipts.append(url=f"scrape://{name}?" + urllib.parse.urlencode({"q": query, "l": location or ""}),
                                 status=SCRAPE, source=f"scrape:{name}", query=query, http_status=st["http_status"],
                                 reason=f"{st['state']}: {st['raw_rows']} raw, {st['matched']} matched"
                                        + (f"; {st['error']}" if st["error"] else "") + (f"; {st['partial']}" if st.get("partial") else ""),
                                 content_hash=hashlib.sha256(json.dumps(sorted(r["url"] or "" for r in rows)).encode()).hexdigest(),
                                 now=now)
            st["receipt_hash"] = rc["receipt_hash"]
    wall = time.perf_counter() - t0
    return {"query": query, "location": location, "remote": remote, "sources": statuses,
            "counts": {"raw": sum(s["raw_rows"] for s in statuses.values()), "matched": len(matched),
                       "duplicates_removed": dups, "already_applied": applied, "returned": len(kept),
                       "location_exact": sum(1 for r in kept if r.get("location_match") == "exact"),
                       "working_sources": sum(1 for s in statuses.values() if s["state"] in ("ok", "partial")),
                       "failed_sources": sum(1 for s in statuses.values() if s["state"] not in ("ok", "partial"))},
            "rows": kept, "wall_s": round(wall, 3), "excluded_sources": EXCLUDED}


def index_rows(index, rows, now=None):
    """Write scraped rows into the discovery index (ats='scrape', slug=source) so `search` finds them."""
    now = now or _now()
    by_src = {}
    for r in rows:
        by_src.setdefault(r["source"], []).append(r)
    n = 0
    with index.db:
        for src, rs in by_src.items():
            for r in rs:
                index.db.execute(
                    """INSERT INTO roles(ats, slug, job_id, title, employer, location, url, canonical_url, snippet,
                                         updated_at, active, first_seen, last_seen) VALUES ('scrape',?,?,?,?,?,?,?,?,?,1,?,?)
                       ON CONFLICT(ats, slug, job_id) DO UPDATE SET title=excluded.title, employer=excluded.employer,
                         location=excluded.location, snippet=excluded.snippet, updated_at=excluded.updated_at,
                         active=1, last_seen=excluded.last_seen""",
                    (src, r["canonical_url"], r["title"], r["employer"], r["location"], r["url"], r["canonical_url"],
                     r["snippet"], r["posted_at"], now, now))
                n += 1
    return n


def to_candidates(rows):
    return [{"url": r["url"], "title": r["title"], "employer": r["employer"], "location": r["location"],
             "source": f"scrape:{r['source']}"} for r in rows]
