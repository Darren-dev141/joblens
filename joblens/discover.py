"""Discovery: sync public Greenhouse / Lever / Ashby / SmartRecruiters / Recruitee / Workable / Workday job boards into a local SQLite FTS5 index (stdlib only).

* Boards are fetched concurrently (bounded pool + per-host cap) with conditional requests: the stored
  ETag goes out as If-None-Match and Last-Modified as If-Modified-Since, so a warm sync of an unchanged
  board is a 304 with an empty body. If a server ignores both, an identical body hash is also skipped.
* Results are written by one thread in registry order (deterministic), one transaction per board; roles
  that disappear from a board are marked inactive, never deleted.
* `search` is a local FTS5 (bm25) query with dedup by employer|title|location; with a ledger it
  drops postings already applied to and annotates ones the ledger knows.
No API keys; only public board endpoints. Every URL passes the SSRF guard first.
"""
import csv
import gzip
import hashlib
import html
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone

from . import concurrency, ledger as ledger_mod, liveness

SUPPORTED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "workable", "workday")
PAGED_ATS = {"smartrecruiters": 100, "workday": 20}  # page size; other boards answer in one response
MAX_PAGES = {"smartrecruiters": 20, "workday": 50}  # caps: 2,000 / 1,000 roles per board
_SLUG_RE = {"recruitee": re.compile(r"[a-z0-9][a-z0-9-]{0,62}"),
            "workday": re.compile(r"[a-z0-9][a-z0-9-]{0,62}(?:\.wd\d{1,3})?/[A-Za-z0-9_-]{1,100}")}
_DEFAULT_SLUG = re.compile(r"[A-Za-z0-9._-]{1,100}")
DEFAULT_INDEX = "discover.db"
USER_AGENT = "JobLens-discover/2.2 (+https://github.com/Darren-dev141/joblens)"
SNIPPET_CHARS = 280

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
  ats TEXT NOT NULL, slug TEXT NOT NULL, company TEXT, etag TEXT, last_modified TEXT, body_sha TEXT,
  synced_at TEXT, status TEXT, http_status INTEGER, job_count INTEGER DEFAULT 0, error TEXT,
  PRIMARY KEY (ats, slug)
);
CREATE TABLE IF NOT EXISTS roles (
  id INTEGER PRIMARY KEY, ats TEXT NOT NULL, slug TEXT NOT NULL, job_id TEXT NOT NULL,
  title TEXT, employer TEXT, location TEXT, url TEXT, canonical_url TEXT, snippet TEXT,
  updated_at TEXT, active INTEGER NOT NULL DEFAULT 1, first_seen TEXT, last_seen TEXT,
  UNIQUE (ats, slug, job_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS roles_fts USING fts5(
  title, employer, location, ats, url UNINDEXED, snippet, updated_at UNINDEXED,
  content='roles', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS roles_ai AFTER INSERT ON roles BEGIN
  INSERT INTO roles_fts(rowid, title, employer, location, ats, url, snippet, updated_at)
  VALUES (new.id, new.title, new.employer, new.location, new.ats, new.url, new.snippet, new.updated_at);
END;
CREATE TRIGGER IF NOT EXISTS roles_ad AFTER DELETE ON roles BEGIN
  INSERT INTO roles_fts(roles_fts, rowid, title, employer, location, ats, url, snippet, updated_at)
  VALUES ('delete', old.id, old.title, old.employer, old.location, old.ats, old.url, old.snippet, old.updated_at);
END;
CREATE TRIGGER IF NOT EXISTS roles_au AFTER UPDATE OF title, employer, location, url, snippet, updated_at ON roles BEGIN
  INSERT INTO roles_fts(roles_fts, rowid, title, employer, location, ats, url, snippet, updated_at)
  VALUES ('delete', old.id, old.title, old.employer, old.location, old.ats, old.url, old.snippet, old.updated_at);
  INSERT INTO roles_fts(rowid, title, employer, location, ats, url, snippet, updated_at)
  VALUES (new.id, new.title, new.employer, new.location, new.ats, new.url, new.snippet, new.updated_at);
END;
CREATE INDEX IF NOT EXISTS roles_board ON roles(ats, slug);
"""


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- board lists

def _norm_board(b):
    if isinstance(b, str):
        ats, _, slug = b.partition(":")
        b = {"ats": ats, "slug": slug}
    ats = (b.get("ats") or "").strip().lower()
    slug = (b.get("slug") or b.get("token") or b.get("board") or "").strip()
    if ats == "recruitee":
        slug = slug.lower()
    if ats not in SUPPORTED_ATS or not slug or ".." in slug or not _SLUG_RE.get(ats, _DEFAULT_SLUG).fullmatch(slug):
        return None
    return {"ats": ats, "slug": slug, "company": (b.get("company") or b.get("name") or "").strip() or None}


def load_boards(spec):
    """`builtin`, a JSON file (list, or {"boards": [...]}; items {ats, slug, company} or "ats:slug"),
    or a CSV with ats,slug[,company] columns. Unsupported ATSes and malformed slugs are dropped."""
    if spec in (None, "", "builtin"):
        from .boards_registry import STARTER_BOARDS
        raw = STARTER_BOARDS
    elif str(spec).lower().endswith(".csv"):
        with open(spec, newline="", encoding="utf-8") as f:
            raw = list(csv.DictReader(f))
    else:
        with open(spec, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            raw = raw.get("boards", [])
    out, seen = [], set()
    for b in raw:
        nb = _norm_board(b)
        if nb and (nb["ats"], nb["slug"].lower()) not in seen:
            seen.add((nb["ats"], nb["slug"].lower()))
            out.append(nb)
    return out


def api_url(ats, slug, content=False, page=0):
    if ats == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs" + ("?content=true" if content else "")
    if ats == "lever":
        return f"https://api.lever.co/v0/postings/{slug}?mode=json"
    if ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    if ats == "smartrecruiters":
        return f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit={PAGED_ATS[ats]}&offset={page * PAGED_ATS[ats]}"
    if ats == "recruitee":
        return f"https://{slug}.recruitee.com/api/offers/"
    if ats == "workable":
        return f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
    if ats == "workday":
        host, tenant, site = workday_parts(slug)
        return f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    raise ValueError(f"unsupported ats {ats!r}")


def workday_parts(slug):
    """'nvidia.wd5/NVIDIAExternalCareerSite' -> (host, tenant, site)."""
    hostpart, _, site = slug.partition("/")
    tenant = hostpart.split(".")[0]
    return f"{hostpart}.myworkdayjobs.com", tenant, site


# ---------------------------------------------------------------- parsing

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _plain(s):
    if not s:
        return ""
    return _WS.sub(" ", html.unescape(_TAG.sub(" ", html.unescape(str(s))))).strip()


def _snippet(s):
    s = _plain(s)
    return s[:SNIPPET_CHARS].rsplit(" ", 1)[0] if len(s) > SNIPPET_CHARS else s


def _iso_ms(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_board(ats, slug, payload, company=None):
    """Normalize one board payload to [{job_id, title, employer, location, url, snippet, updated_at}]."""
    employer = company or slug
    rows = []
    if ats == "greenhouse":
        for j in (payload or {}).get("jobs") or []:
            rows.append({"job_id": str(j.get("id")), "title": j.get("title"),
                         "employer": j.get("company_name") or employer,
                         "location": ((j.get("location") or {}).get("name") or ""),
                         "url": j.get("absolute_url"), "snippet": _snippet(j.get("content")),
                         "updated_at": j.get("updated_at") or j.get("first_published")})
    elif ats == "lever":
        for j in payload if isinstance(payload, list) else []:
            cat = j.get("categories") or {}
            loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
            rows.append({"job_id": str(j.get("id")), "title": j.get("text"), "employer": employer,
                         "location": loc or "", "url": j.get("hostedUrl"),
                         "snippet": _snippet(j.get("descriptionPlain") or j.get("description")),
                         "updated_at": _iso_ms(j.get("updatedAt") or j.get("createdAt"))})
    elif ats == "ashby":
        for j in (payload or {}).get("jobs") or []:
            if j.get("isListed") is False:
                continue
            rows.append({"job_id": str(j.get("id")), "title": j.get("title"), "employer": employer,
                         "location": j.get("location") or "", "url": j.get("jobUrl"),
                         "snippet": _snippet(j.get("descriptionPlain") or j.get("descriptionHtml")),
                         "updated_at": j.get("publishedAt")})
    elif ats == "smartrecruiters":
        for j in (payload or {}).get("content") or []:
            loc = j.get("location") or {}
            where = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            if loc.get("remote"):
                where = (where + " (Remote)").strip()
            rows.append({"job_id": str(j.get("id")), "title": j.get("name"),
                         "employer": (j.get("company") or {}).get("name") or employer, "location": _WS.sub(" ", where.replace(", ,", ",")),
                         "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}", "snippet": "",
                         "updated_at": j.get("releasedDate")})
    elif ats == "recruitee":
        for j in (payload or {}).get("offers") or []:
            if j.get("status") not in (None, "published"):
                continue
            rows.append({"job_id": str(j.get("id")), "title": j.get("title"), "employer": j.get("company_name") or employer,
                         "location": j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x),
                         "url": j.get("careers_url"), "snippet": _snippet(j.get("description")),
                         "updated_at": j.get("published_at") or j.get("updated_at")})
    elif ats == "workable":
        emp = (payload or {}).get("name") or employer
        for j in (payload or {}).get("jobs") or []:
            where = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
            if j.get("telecommuting"):
                where = (where + " (Remote)").strip()
            rows.append({"job_id": str(j.get("shortcode")), "title": j.get("title"), "employer": emp, "location": where,
                         "url": j.get("url") or f"https://apply.workable.com/j/{j.get('shortcode')}", "snippet": "",
                         "updated_at": j.get("published_on") or j.get("created_at")})
    elif ats == "workday":
        host, _, site = workday_parts(slug)
        for j in (payload or {}).get("jobPostings") or []:
            path = j.get("externalPath")
            if not path:
                continue
            rows.append({"job_id": path, "title": j.get("title"), "employer": employer,
                         "location": j.get("locationsText") or "", "url": f"https://{host}/{site}{path}",
                         "snippet": "", "updated_at": j.get("postedOn")})
    return [r for r in rows if r["job_id"] not in (None, "None") and r["title"] and r["url"]]


# ---------------------------------------------------------------- HTTP

def http_get(url, headers=None, timeout=20, max_bytes=liveness.MAX_JSON_BYTES, data=None):
    """GET (or POST when `data` is given) with conditional headers. Returns {status, headers, body, error};
    304 is a normal answer."""
    problem = liveness.check_url_safe(url)
    if problem:
        return {"status": None, "headers": {}, "body": b"", "error": problem}
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip, deflate", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(url, headers=hdrs, data=data, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(max_bytes + 1)
            hdrs = {k.lower(): v for k, v in r.headers.items()}
            status = r.status
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in (e.headers or {}).items()}
        return {"status": e.code, "headers": hdrs, "body": b"", "error": None if e.code == 304 else f"HTTP {e.code}"}
    except Exception as e:  # network errors are per-board results, never fatal for the sync
        return {"status": None, "headers": {}, "body": b"", "error": f"{type(e).__name__}: {e}"}
    if len(body) > max_bytes:
        return {"status": status, "headers": hdrs, "body": b"", "error": "response too large"}
    enc = hdrs.get("content-encoding", "")
    try:
        if enc == "gzip":
            body = gzip.decompress(body)
        elif enc == "deflate":
            body = zlib.decompress(body)
    except Exception as e:
        return {"status": status, "headers": hdrs, "body": b"", "error": f"decode: {e}"}
    return {"status": status, "headers": hdrs, "body": body, "error": None}


# ---------------------------------------------------------------- index

class Index:
    def __init__(self, path=DEFAULT_INDEX):
        self.path = path
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def board_state(self, ats, slug):
        r = self.db.execute("SELECT * FROM boards WHERE ats=? AND slug=?", (ats, slug)).fetchone()
        return dict(r) if r else {}

    def stats(self):
        q = lambda s: self.db.execute(s).fetchone()[0]
        return {"boards": q("SELECT COUNT(*) FROM boards"), "boards_ok": q("SELECT COUNT(*) FROM boards WHERE error IS NULL"),
                "roles_active": q("SELECT COUNT(*) FROM roles WHERE active=1"), "roles_total": q("SELECT COUNT(*) FROM roles"),
                "db_bytes": sum(os.path.getsize(p) for p in (self.path, self.path + "-wal") if os.path.exists(p))}

    def apply(self, board, result, now):
        """Write one board's fetch result (single thread, one transaction)."""
        ats, slug = board["ats"], board["slug"]
        with self.db:
            if result["outcome"] in ("updated",):
                seen = []
                for r in result["rows"]:
                    canon = ledger_mod.canonical_url(r["url"])
                    self.db.execute(
                        """INSERT INTO roles(ats, slug, job_id, title, employer, location, url, canonical_url, snippet,
                                             updated_at, active, first_seen, last_seen)
                           VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)
                           ON CONFLICT(ats, slug, job_id) DO UPDATE SET title=excluded.title, employer=excluded.employer,
                             location=excluded.location, url=excluded.url, canonical_url=excluded.canonical_url,
                             snippet=excluded.snippet, updated_at=excluded.updated_at, active=1, last_seen=excluded.last_seen""",
                        (ats, slug, r["job_id"], r["title"], r["employer"], r["location"], r["url"], canon, r["snippet"],
                         r["updated_at"], now, now))
                    seen.append(r["job_id"])
                self.db.execute("CREATE TEMP TABLE IF NOT EXISTS _seen(job_id TEXT PRIMARY KEY)")
                self.db.execute("DELETE FROM _seen")
                self.db.executemany("INSERT OR IGNORE INTO _seen VALUES (?)", [(j,) for j in seen])
                self.db.execute("""UPDATE roles SET active=0 WHERE ats=? AND slug=? AND active=1
                                   AND job_id NOT IN (SELECT job_id FROM _seen)""", (ats, slug))
            h = result.get("headers") or {}
            prev = self.board_state(ats, slug)
            job_count = len(result["rows"]) if result["outcome"] == "updated" else prev.get("job_count", 0)
            self.db.execute(
                """INSERT INTO boards(ats, slug, company, etag, last_modified, body_sha, synced_at, status, http_status, job_count, error)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ats, slug) DO UPDATE SET company=COALESCE(excluded.company, boards.company),
                     etag=COALESCE(excluded.etag, boards.etag), last_modified=COALESCE(excluded.last_modified, boards.last_modified),
                     body_sha=COALESCE(excluded.body_sha, boards.body_sha), synced_at=excluded.synced_at,
                     status=excluded.status, http_status=excluded.http_status, job_count=excluded.job_count, error=excluded.error""",
                (ats, slug, board.get("company"), h.get("etag"), h.get("last-modified"), result.get("body_sha"), now,
                 result["outcome"], result.get("http_status"), job_count, result.get("error")))


RETRY_429 = (1.5, 4.0)  # seconds to wait before each retry of a rate-limited (429) request


def _get_retry(get, url, headers, data=None, sleep=time.sleep):
    """One request, retried after a pause when the server answers 429 (honours a short Retry-After)."""
    for wait in (0,) + RETRY_429:
        if wait:
            sleep(wait)
        r = get(url, headers, data=data) if data is not None else get(url, headers)
        if r.get("status") != 429:
            return r
        ra = (r.get("headers") or {}).get("retry-after")
        if ra and ra.isdigit() and int(ra) > 10:
            return r  # asked to wait longer than we are willing to block a sync
    return r


def _wd_body(offset):
    return {"appliedFacets": {}, "limit": PAGED_ATS["workday"], "offset": offset, "searchText": ""}


def fetch_board(board, state, get=http_get, content=False, force=False):
    """Fetch + parse one board (runs in a worker thread; touches no database)."""
    url = api_url(board["ats"], board["slug"], content)
    headers = {}
    if not force:
        if state.get("etag"):
            headers["If-None-Match"] = state["etag"]
        if state.get("last_modified"):
            headers["If-Modified-Since"] = state["last_modified"]
    t0 = time.perf_counter()
    r = _get_retry(get, url, headers, _wd_body(0) if board["ats"] == "workday" else None)
    out = {"url": url, "http_status": r["status"], "headers": r["headers"], "rows": [],
           "ms": round((time.perf_counter() - t0) * 1000, 1), "bytes": len(r["body"] or b"")}
    if r["status"] == 304:
        return {**out, "outcome": "not_modified"}
    if r["error"] or r["status"] != 200:
        return {**out, "outcome": "error", "error": r["error"] or f"HTTP {r['status']}"}
    try:
        payload = json.loads(r["body"])
    except ValueError as e:
        return {**out, "outcome": "error", "error": f"bad json: {e}"}
    bodies, rows = [r["body"]], parse_board(board["ats"], board["slug"], payload, board.get("company"))
    if board["ats"] in PAGED_ATS:  # follow pages (sequentially: one board, one host)
        size, total = PAGED_ATS[board["ats"]], payload.get("totalFound", payload.get("total")) or 0
        page = 1
        while page < MAX_PAGES[board["ats"]] and page * size < total:
            purl = api_url(board["ats"], board["slug"], content, page)
            pr = _get_retry(get, purl, {}, _wd_body(page * size) if board["ats"] == "workday" else None)
            if pr["error"] or pr["status"] != 200:
                return {**out, "outcome": "error", "error": f"page {page}: {pr['error'] or pr['status']}"}
            try:
                more = parse_board(board["ats"], board["slug"], json.loads(pr["body"]), board.get("company"))
            except ValueError as e:
                return {**out, "outcome": "error", "error": f"page {page}: bad json: {e}"}
            if not more:
                break
            bodies.append(pr["body"])
            out["bytes"] += len(pr["body"])
            rows += more
            page += 1
        out["pages"] = page
    sha = hashlib.sha256(b"".join(bodies)).hexdigest()
    if not force and state.get("body_sha") == sha:
        return {**out, "outcome": "unchanged_hash", "body_sha": sha}
    seen, uniq = set(), []
    for row in rows:
        if row["job_id"] not in seen:
            seen.add(row["job_id"])
            uniq.append(row)
    return {**out, "outcome": "updated", "rows": uniq, "body_sha": sha}


def sync(index, boards, *, workers=24, per_host=8, content=False, force=False, get=http_get, now=None):
    """Sync `boards` into `index`. Returns counts, wall time, boards/s, bytes downloaded."""
    t0 = time.perf_counter()
    now = now or _now()
    states = {(b["ats"], b["slug"]): index.board_state(b["ats"], b["slug"]) for b in boards}
    limiter = concurrency.HostLimiter(per_host)

    def work(b):
        url = api_url(b["ats"], b["slug"], content)
        with limiter.sem(url):
            return fetch_board(b, states[(b["ats"], b["slug"])], get=get, content=content, force=force)

    counts, byts, roles_written, errors = {}, 0, 0, []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(boards) or 1))) as pool:
        for b, res in zip(boards, pool.map(work, boards)):  # consumed (and written) in registry order
            index.apply(b, res, now)
            counts[res["outcome"]] = counts.get(res["outcome"], 0) + 1
            byts += res["bytes"]
            roles_written += len(res["rows"])
            if res["outcome"] == "error":
                errors.append({"ats": b["ats"], "slug": b["slug"], "error": res.get("error")})
    wall = time.perf_counter() - t0
    return {"boards": len(boards), "outcomes": counts, "roles_written": roles_written, "bytes_downloaded": byts,
            "wall_s": round(wall, 3), "boards_per_s": round(len(boards) / wall, 2) if wall else None,
            "errors": errors[:50], "error_count": len(errors), "index": index.stats()}


# ---------------------------------------------------------------- search

def fts_query(q):
    toks = re.findall(r"\w+", q or "", re.UNICODE)
    if not toks:
        raise ValueError("empty query")
    return " ".join('"%s"*' % t.replace('"', "") for t in toks)


def search(index, query, *, limit=20, ats=None, led=None, lane=None, include_handled=False):
    t0 = time.perf_counter()
    sql = """SELECT r.id, r.ats, r.slug, r.job_id, r.title, r.employer, r.location, r.url, r.canonical_url,
                    r.snippet, r.updated_at, bm25(roles_fts, 10.0, 4.0, 2.0, 0.5, 0.0, 1.0, 0.0) AS rank
             FROM roles_fts JOIN roles r ON r.id = roles_fts.rowid
             WHERE roles_fts MATCH ? AND r.active=1""" + (" AND r.ats=?" if ats else "") + \
          " ORDER BY rank LIMIT ?"
    args = [fts_query(query)] + ([ats] if ats else []) + [max(1, int(limit)) * 4]
    rows = [dict(r) for r in index.db.execute(sql, args)]
    took = (time.perf_counter() - t0) * 1000
    hits, keys, dup, handled = [], set(), 0, 0
    for r in rows:
        k = ledger_mod.dedupe_key(r["employer"], r["title"], r["location"]) or r["canonical_url"]
        if k in keys:
            dup += 1
            continue
        keys.add(k)
        if led is not None:
            p = led.get_posting(r["url"]) or led.find_duplicate(r["employer"], r["title"], r["location"])
            if p:
                r["ledger_posting_id"], r["ledger_status"] = p["id"], p["status"]
                if led.is_handled(p["id"], lane):
                    handled += 1
                    if not include_handled:
                        continue
                    r["already_applied"] = True
        r["rank"] = round(r["rank"], 3)
        hits.append(r)
        if len(hits) >= limit:
            break
    return {"query": query, "fts": args[0], "fts_ms": round(took, 3), "hits": hits,
            "deduped": dup, "excluded_already_applied": 0 if include_handled else handled}


def to_candidates(hits):
    """Search hits -> pipeline.ingest candidates (live gate, pre-flight, ledger dedup, applied-skip)."""
    return [{"url": h["url"], "title": h["title"], "employer": h["employer"], "location": h["location"],
             "source": f"discover:{h['ats']}"} for h in hits]
