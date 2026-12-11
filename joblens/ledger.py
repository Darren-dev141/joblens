"""SQLite single source of truth (`jobs.db`).

Tables: postings, applications, lanes, runs. Everything else JobLens writes
(feed JSON, digest markdown) is a *derived export* regenerated from this file;
nothing reads an export back as the record. Deduplication happens here too, so
a posting you already acted on can never be re-served by a digest or a search.
"""
import json
import os
import re
import sqlite3
import urllib.parse

from .receipts import utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS postings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  canonical_url TEXT NOT NULL UNIQUE,
  dedupe_key TEXT,
  employer TEXT, title TEXT, location TEXT, work_mode TEXT, ats_type TEXT,
  status TEXT NOT NULL DEFAULT 'NEW',
  preflight_verdict TEXT,
  coverage_score REAL,
  source TEXT,
  first_seen_at TEXT NOT NULL,
  last_verified_at TEXT,
  raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_postings_dedupe ON postings(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_postings_status ON postings(status);
CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  posting_id INTEGER NOT NULL REFERENCES postings(id),
  lane TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  applied_at TEXT,
  confirmation_id TEXT,
  notes TEXT,
  UNIQUE(posting_id, lane)
);
CREATE TABLE IF NOT EXISTS lanes (
  name TEXT PRIMARY KEY,
  description TEXT,
  filters_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  lane TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  params_json TEXT,
  counts_json TEXT,
  receipt_head TEXT
);
"""

# Application states that mean "still a plan"; every other state means the
# posting has been handled and must never be served again.
OPEN_STATES = frozenset({"PLANNED", "QUEUED"})
APPLICATION_STATES = frozenset({"PLANNED", "QUEUED", "APPLIED", "CONFIRMED", "INTERVIEW",
                                "OFFER", "REJECTED", "WITHDRAWN", "SKIPPED"})
MAX_STORED_TEXT = 20000
_TRACKING = re.compile(r"^(utm_.*|gh_src|gh_jid|lever-source.*|source|src|ref|refid|trk|fbclid|gclid|mc_.*)$", re.I)


def canonical_url(url):
    """Normalize a posting URL so trivial variants dedup to one row."""
    p = urllib.parse.urlparse((url or "").strip())
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    query.sort()
    path = re.sub(r"/+$", "", p.path) or ""
    if host in ("linkedin.com",) or host.endswith(".linkedin.com"):
        host = "linkedin.com"
        m = re.match(r"^/jobs/view/(?:.*-)?(\d+)$", path)  # slug URLs and /jobs/view/<id> are the same posting
        if m:
            path = f"/jobs/view/{m.group(1)}"
    return urllib.parse.urlunparse(((p.scheme or "https").lower(), host + port, path, "", urllib.parse.urlencode(query), ""))


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


# A posting known to be dead stays dead through transient non-answers (network error, bot wall,
# unverifiable page); any definite answer (LIVE, or another dead state) still replaces it.
STICKY_STATUSES = ("CLOSED", "EXPIRED", "NOT_FOUND", "REDIRECTED_AWAY")
NON_ANSWER_STATUSES = ("ERROR", "BLOCKED", "UNVERIFIED")


def dedupe_key(employer, title, location):
    """Same role posted at two URLs shares a key; None when employer or title is unknown."""
    if not _norm(employer) or not _norm(title):
        return None
    return "|".join((_norm(employer), _norm(title), _norm(location)))


def employer_from_url(url):
    """Best-effort employer slug for common ATS hosts (never invents a name)."""
    p = urllib.parse.urlparse(url)
    host, parts = (p.hostname or "").lower(), [x for x in p.path.split("/") if x]
    if host.endswith(("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com")) and parts:
        return parts[0]
    if host.endswith(("myworkdayjobs.com", "icims.com", "workable.com", "breezy.hr")):
        return host.split(".")[0]
    return None


class Ledger:
    def __init__(self, path="jobs.db"):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    # ---- postings -------------------------------------------------------
    def get_posting(self, ref):
        """Fetch by integer id or by URL (canonicalized). Returns dict or None."""
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            row = self.db.execute("SELECT * FROM postings WHERE id=?", (int(ref),)).fetchone()
        else:
            row = self.db.execute("SELECT * FROM postings WHERE canonical_url=?", (canonical_url(ref),)).fetchone()
        return self._posting(row)

    @staticmethod
    def _posting(row):
        if row is None:
            return None
        d = dict(row)
        d["raw"] = json.loads(d["raw_json"]) if d.get("raw_json") else {}
        return d

    def find_duplicate(self, employer, title, location, exclude_id=None):
        key = dedupe_key(employer, title, location)
        if key is None:
            return None
        row = self.db.execute("SELECT * FROM postings WHERE dedupe_key=? AND id IS NOT ? ORDER BY id LIMIT 1",
                              (key, exclude_id)).fetchone()
        return self._posting(row)

    def upsert_posting(self, url, *, employer=None, title=None, location=None, work_mode=None,
                       ats_type=None, status=None, preflight_verdict=None, coverage_score=None,
                       source=None, verified=False, raw=None, now=None):
        """Insert or update by canonical URL. Returns (id, created). None fields never overwrite."""
        now = now or utc_now()
        canon = canonical_url(url)
        row = self.db.execute("SELECT * FROM postings WHERE canonical_url=?", (canon,)).fetchone()
        raw_json = json.dumps(raw, sort_keys=True) if raw is not None else None
        if row is None:
            cur = self.db.execute(
                "INSERT INTO postings (canonical_url, dedupe_key, employer, title, location, work_mode, ats_type,"
                " status, preflight_verdict, coverage_score, source, first_seen_at, last_verified_at, raw_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (canon, dedupe_key(employer, title, location), employer, title, location, work_mode, ats_type,
                 status or "NEW", preflight_verdict, coverage_score, source, now, now if verified else None, raw_json))
            self.db.commit()
            return cur.lastrowid, True
        if row["status"] in STICKY_STATUSES and status in NON_ANSWER_STATUSES:
            # A failed or inconclusive re-check is not evidence the role reopened: keep the known-closed
            # state (and its stored evidence); only a fresh explicit LIVE/NOT_FOUND/... answer replaces it.
            status, raw_json, verified = None, None, False
        elif status in NON_ANSWER_STATUSES and raw is not None and row["raw_json"]:
            # A failed check must not wipe what a good check stored (posting text, pre-flight reasons, ...):
            # keep the old evidence and only overlay the new reason / receipt.
            try:
                raw_json = json.dumps({**json.loads(row["raw_json"]), **raw}, sort_keys=True)
            except ValueError:
                pass
        merged = {k: (v if v is not None else row[k]) for k, v in dict(
            employer=employer, title=title, location=location, work_mode=work_mode, ats_type=ats_type,
            status=status, preflight_verdict=preflight_verdict, coverage_score=coverage_score,
            source=source, raw_json=raw_json).items()}
        self.db.execute(
            "UPDATE postings SET dedupe_key=?, employer=?, title=?, location=?, work_mode=?, ats_type=?, status=?,"
            " preflight_verdict=?, coverage_score=?, source=?, last_verified_at=?, raw_json=? WHERE id=?",
            (dedupe_key(merged["employer"], merged["title"], merged["location"]), merged["employer"],
             merged["title"], merged["location"], merged["work_mode"], merged["ats_type"], merged["status"],
             merged["preflight_verdict"], merged["coverage_score"], merged["source"],
             now if verified else row["last_verified_at"], merged["raw_json"], row["id"]))
        self.db.commit()
        return row["id"], False

    # ---- applications ---------------------------------------------------
    def record_application(self, posting_id, *, lane="", status="APPLIED", applied_at=None,
                           confirmation_id=None, notes=None):
        status = status.upper()
        if status not in APPLICATION_STATES:
            raise ValueError(f"unknown application status {status!r}; use one of {sorted(APPLICATION_STATES)}")
        if self.get_posting(posting_id) is None:
            raise KeyError(f"no such posting: {posting_id}")
        applied_at = applied_at or (utc_now() if status not in OPEN_STATES else None)
        self.db.execute(
            "INSERT INTO applications (posting_id, lane, status, applied_at, confirmation_id, notes)"
            " VALUES (?,?,?,?,?,?) ON CONFLICT(posting_id, lane) DO UPDATE SET status=excluded.status,"
            " applied_at=COALESCE(excluded.applied_at, applied_at),"
            " confirmation_id=COALESCE(excluded.confirmation_id, confirmation_id),"
            " notes=COALESCE(excluded.notes, notes)",
            (int(posting_id), lane or "", status, applied_at, confirmation_id, notes))
        self.db.commit()

    def applications_for(self, posting_id):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM applications WHERE posting_id=? ORDER BY id", (int(posting_id),))]

    def is_handled(self, posting_id, lane=None):
        """True if the posting has a non-plan application (in `lane`, or in any lane when None)."""
        q = "SELECT 1 FROM applications WHERE posting_id=? AND status NOT IN ('PLANNED','QUEUED')"
        args = [int(posting_id)]
        if lane:
            q += " AND lane IN (?, '')"  # lane-less applications count for every lane
            args.append(lane)
        return self.db.execute(q + " LIMIT 1", args).fetchone() is not None

    # ---- lanes ----------------------------------------------------------
    def upsert_lane(self, name, *, description=None, filters=None, now=None):
        if not name or not str(name).strip():
            raise ValueError("lane name required")
        self.db.execute(
            "INSERT INTO lanes (name, description, filters_json, created_at) VALUES (?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET description=COALESCE(excluded.description, description),"
            " filters_json=excluded.filters_json",
            (name, description, json.dumps(filters or {}, sort_keys=True), now or utc_now()))
        self.db.commit()

    def get_lane(self, name):
        row = self.db.execute("SELECT * FROM lanes WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["filters"] = json.loads(d.pop("filters_json"))
        return d

    def list_lanes(self):
        return [self.get_lane(r["name"]) for r in self.db.execute("SELECT name FROM lanes ORDER BY name")]

    # ---- runs -----------------------------------------------------------
    def start_run(self, kind, lane=None, params=None, now=None):
        cur = self.db.execute("INSERT INTO runs (kind, lane, started_at, params_json) VALUES (?,?,?,?)",
                              (kind, lane, now or utc_now(), json.dumps(params or {}, sort_keys=True)))
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run_id, counts, receipt_head=None, now=None):
        self.db.execute("UPDATE runs SET finished_at=?, counts_json=?, receipt_head=? WHERE id=?",
                        (now or utc_now(), json.dumps(counts, sort_keys=True), receipt_head, run_id))
        self.db.commit()

    def last_run(self, kind, lane=None):
        q, args = "SELECT * FROM runs WHERE kind=? AND finished_at IS NOT NULL", [kind]
        if lane:
            q += " AND lane=?"
            args.append(lane)
        row = self.db.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None

    # ---- views ----------------------------------------------------------
    def active(self, lane=None, since=None):
        """Verified-live postings that are not hard-stopped and not already handled, best coverage first."""
        filters = (self.get_lane(lane) or {}).get("filters", {}) if lane else {}
        out = []
        rows = self.db.execute(
            "SELECT * FROM postings WHERE status='LIVE' AND COALESCE(preflight_verdict,'') != 'HARD_STOP'"
            " ORDER BY COALESCE(coverage_score,-1) DESC, id")
        for row in rows:
            p = self._posting(row)
            if self.is_handled(p["id"], lane):
                continue
            if since and p["first_seen_at"] <= since:
                continue
            if not lane_matches(filters, p):
                continue
            out.append(p)
        return out

    def summary(self, lane=None):
        d = self.db
        by = lambda sql: {r[0] or "NONE": r[1] for r in d.execute(sql)}
        active = self.active(lane)
        return {
            "db": self.path, "lane": lane,
            "postings": d.execute("SELECT COUNT(*) FROM postings").fetchone()[0],
            "by_status": by("SELECT status, COUNT(*) FROM postings GROUP BY status"),
            "by_preflight": by("SELECT preflight_verdict, COUNT(*) FROM postings GROUP BY preflight_verdict"),
            "applications": by("SELECT status, COUNT(*) FROM applications GROUP BY status"),
            "lanes": [l["name"] for l in self.list_lanes()],
            "runs": d.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
            "active_count": len(active),
            "active": [{"id": p["id"], "title": p["title"], "employer": p["employer"], "url": p["canonical_url"],
                        "coverage_score": p["coverage_score"], "preflight": p["preflight_verdict"]}
                       for p in active[:25]],
        }

    # ---- derived exports (never read back as the record) ----------------
    def export_feed(self, path, lane=None, now=None):
        now = now or utc_now()
        records = []
        for p in self.active(lane):
            records.append({
                "id": f"P{p['id']:04d}", "title": p["title"], "employer": p["employer"],
                "posting_url": p["canonical_url"], "status": "FEED_LIVE",
                "verified_at": (p["last_verified_at"] or now)[:10], "coverage_score": p["coverage_score"],
                "preflight": p["preflight_verdict"], "receipt_hash": p["raw"].get("receipt_hash"),
                "evidence": [{"signal": "live_gate_passed", "observer": "joblens-liveness",
                              "date": (p["last_verified_at"] or now)[:10], "url": p["canonical_url"],
                              "finding": p["raw"].get("live_reason", "")}]})
        data = {"collected_at": now, "lane": lane, "derived_export": True, "source_of_truth": os.path.basename(self.path),
                "records": records, "metrics": {"total": len(records)}}
        _write(path, json.dumps(data, indent=1).replace("<", "\\u003c"))
        return data

    def export_digest(self, path=None, lane=None, new_only=False, since=None, now=None):
        """Markdown digest of the active set. `new_only` uses the last digest run for this lane as the cutoff."""
        now = now or utc_now()
        if new_only and not since:
            last = self.last_run("digest", lane)
            since = last["started_at"] if last else None
        run = self.start_run("digest", lane, {"new_only": new_only, "since": since}, now=now)
        items = self.active(lane, since=since)
        lines = [f"# JobLens digest — {now[:10]}" + (f" (lane: {lane})" if lane else ""), "",
                 f"{len(items)} verified-live posting(s) not yet handled" + (f" since {since}" if since else "") + ".",
                 "_Derived from jobs.db; edit the ledger, not this file._", ""]
        for p in items:
            score = "n/a" if p["coverage_score"] is None else f"{p['coverage_score']:.0f}/100"
            lines.append(f"- **{p['title'] or '(untitled)'}** — {p['employer'] or 'unknown employer'}"
                         f" · {p['work_mode'] or '?'} · coverage {score} · preflight {p['preflight_verdict'] or 'n/a'}"
                         f" · id {p['id']}\n  {p['canonical_url']}")
        text = "\n".join(lines) + "\n"
        if path:
            _write(path, text)
        self.finish_run(run, {"items": len(items)}, now=now)
        return text, items


def lane_matches(filters, posting):
    """Apply a lane's include/exclude keywords, locations and work modes to a posting row."""
    if not filters:
        return True
    hay = _norm(" ".join(str(posting.get(k) or "") for k in ("title", "employer", "location")))
    inc = [_norm(k) for k in filters.get("include_keywords", []) if _norm(k)]
    exc = [_norm(k) for k in filters.get("exclude_keywords", []) if _norm(k)]
    if inc and not any(k in hay for k in inc):
        return False
    if any(k in hay for k in exc):
        return False
    modes = [m.lower() for m in filters.get("work_modes", [])]
    if modes and (posting.get("work_mode") or "").lower() not in modes:
        return False
    locs = [_norm(l) for l in filters.get("locations", []) if _norm(l)]
    if locs and not any(l in _norm(posting.get("location")) for l in locs):
        return (posting.get("work_mode") or "").lower() == "remote" and "remote" in [m for m in modes]
    return True


def _write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
