"""Unified pipeline.

source (Firecrawl search | JSON file | URL list) -> live-only ATS gate -> ledger-backed dedup
-> ATS Pre-Flight policy -> per-requirement coverage score -> jobs.db upsert + hash-chained receipts.

The original `search_and_verify` / `write_feed` (stateless, no ledger) are kept as-is.
"""
import json
import os
import re

from . import ledger as ledger_mod, liveness, metadata, preflight, scorer
from .firecrawl import FirecrawlClient, FirecrawlFetcher
from .receipts import ReceiptLog, sha256_text, utc_now

DEFAULT_RECEIPTS = os.path.join("data", "receipts.jsonl")


def make_fetcher(client=None):
    client = client or FirecrawlClient.from_env()
    if client.configured:
        return FirecrawlFetcher(client), client
    return liveness.UrllibFetcher(), client


def verify_url(url, *, fetcher=None, receipts=None, source="manual", query=None, expected_title=None, now=None,
               board_cache=None, verdict=None):
    """Gate one URL; write a receipt for every outcome (live or not). `verdict` = an already computed
    classification (from a concurrent prefetch); the receipt is still written here, by the caller's thread."""
    v = verdict or liveness.classify(url, fetcher=fetcher, expected_title=expected_title, board_cache=board_cache)
    receipt = None
    if receipts is not None:
        receipt = receipts.append(
            url=url, status=v.status, source=source, query=query,
            content_hash=sha256_text(v.text) if v.text else None,
            http_status=v.http_status, final_url=v.final_url, reason=v.reason,
            title=v.title or expected_title, now=now)
    return v, receipt


def search_and_verify(query, *, client=None, fetcher=None, receipts=None, limit=10):
    """Run a Firecrawl search, gate every hit, return {live, rejected, counts}."""
    if client is None:
        fetcher_default, client = make_fetcher()
        fetcher = fetcher or fetcher_default
    if not client.configured:
        raise RuntimeError("search needs Firecrawl: set FIRECRAWL_API_KEY or FIRECRAWL_BASE_URL "
                           "(use `check` for URLs you already have)")
    fetcher = fetcher or FirecrawlFetcher(client)
    source = f"firecrawl:{client.base_url}"
    live, rejected, counts, seen = [], [], {}, set()
    for hit in client.search(query, limit=limit):
        if hit["url"] in seen:
            continue
        seen.add(hit["url"])
        v, rc = verify_url(hit["url"], fetcher=fetcher, receipts=receipts, source=source, query=query,
                           expected_title=None)
        counts[v.status] = counts.get(v.status, 0) + 1
        item = {"url": hit["url"], "title": v.title or hit.get("title"), "status": v.status,
                "reason": v.reason, "receipt_hash": rc["receipt_hash"] if rc else None}
        (live if v.live else rejected).append(item)
    return {"query": query, "live": live, "rejected": rejected, "counts": counts}


def write_feed(result, path, now=None):
    """Write a live-only feed (dashboard record shape: FEED_LIVE with an evidence entry)."""
    now = now or utc_now()
    records = []
    for i, it in enumerate(result["live"], 1):
        records.append({
            "id": f"S{i:03d}", "title": it["title"], "posting_url": it["url"],
            "status": "FEED_LIVE", "verified_at": now[:10], "receipt_hash": it["receipt_hash"],
            "evidence": [{"signal": "live_gate_passed", "observer": "joblens-liveness",
                          "date": now[:10], "url": it["url"], "finding": it["reason"]}],
        })
    data = {"collected_at": now, "query": result["query"], "records": records,
            "metrics": {"total": len(records), "rejected": len(result["rejected"]),
                        "status_counts": result["counts"]}}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=1).replace("<", "\\u003c"))
    return data


# ---------------------------------------------------------------------------
# Unified, ledger-backed pipeline
# ---------------------------------------------------------------------------
DEFAULT_DB = "jobs.db"
DEFAULT_CONFIG = "joblens.json"

SAMPLE_CONFIG = {
    "db": DEFAULT_DB,
    "receipts": DEFAULT_RECEIPTS,
    "policy": preflight.DEFAULT_POLICY,
    "lanes": [{
        "name": "example",
        "description": "Rename me: one lane per search profile (role family, location, candidate).",
        "queries": ["data engineer remote"],
        "include_keywords": [],
        "exclude_keywords": ["intern"],
        "work_modes": ["remote", "hybrid"],
        "locations": [],
        "profile": "profile.example.json",
    }],
}
SAMPLE_PROFILE = {
    "skills": ["python", "sql", "data analysis"],
    "tools": ["git", "docker", "postgresql"],
    "domains": ["analytics"],
    "years_experience": 3,
    "years": {"python": 3},
    "aliases": {"postgresql": ["postgres"]},
}


def init_workspace(directory=".", db=None):
    """Create jobs.db plus sample generic config/profile (never overwrites existing files)."""
    created = []
    os.makedirs(directory, exist_ok=True)
    cfg_path = os.path.join(directory, DEFAULT_CONFIG)
    prof_path = os.path.join(directory, "profile.example.json")
    for path, data in ((cfg_path, SAMPLE_CONFIG), (prof_path, SAMPLE_PROFILE)):
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            created.append(path)
    db_path = db or os.path.join(directory, DEFAULT_DB)
    existed = os.path.exists(db_path)
    ledger_mod.Ledger(db_path).close()
    if not existed:
        created.append(db_path)
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    for lane in cfg.get("lanes", []):
        led = ledger_mod.Ledger(db_path)
        try:
            if led.get_lane(lane["name"]) is None:
                led.upsert_lane(lane["name"], description=lane.get("description"),
                                filters={k: v for k, v in lane.items() if k not in ("name", "description")})
        finally:
            led.close()
    return {"created": created, "db": db_path, "config": cfg_path}


def load_config(path=None):
    path = path or DEFAULT_CONFIG
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _extract_location(text):
    """Fallback for text-only pages (e.g. Firecrawl Markdown): a 'Location:' line, else the short
    line right under the first heading."""
    m = re.search(r"(?im)^\s*(?:location|where)\s*[:\-]\s*(.{2,80})$", text or "")
    if m:
        return m.group(1).strip()
    lines = [l.strip() for l in (text or "").splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("#"):
            for nxt in lines[i + 1:i + 3]:
                if nxt and len(nxt) <= 80 and not nxt.startswith(("#", "-", "*")) \
                        and not re.search(r"(?i)^(apply|back to jobs)|[.!?]$", nxt):
                    return nxt
            break
    return None


def collect_candidates(*, queries=(), urls=(), files=(), client=None, limit=10):
    """Pluggable sourcing -> [{url, title?, employer?, location?, work_mode?, source, query?}]."""
    out = []
    for q in queries:
        client = client or FirecrawlClient.from_env()
        if not client.configured:
            raise RuntimeError("query sourcing needs Firecrawl: set FIRECRAWL_API_KEY or FIRECRAWL_BASE_URL "
                               "(or source with --url / --file)")
        for hit in client.search(q, limit=limit):
            out.append({"url": hit["url"], "title": hit.get("title"), "source": f"firecrawl:{client.base_url}", "query": q})
    for u in urls:
        out.append({"url": u, "source": "url"})
    for path in files:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rows = data if isinstance(data, list) else data.get("postings") or data.get("records") or []
        for r in rows:
            url = r.get("url") or r.get("posting_url")
            if url:
                out.append({"url": url, "title": r.get("title"), "employer": r.get("employer") or r.get("company"),
                            "location": r.get("location"), "work_mode": r.get("work_mode"),
                            "source": f"file:{os.path.basename(path)}"})
    return out


def _prefetch_urls(led, candidates, lane):
    """URLs the sequential pass will (probably) fetch: same skip rules, evaluated against the ledger as it
    is before the run. A URL skipped later anyway is only a wasted fetch, never a different outcome."""
    seen, out = set(), []
    for cand in candidates:
        url = cand["url"]
        canon = ledger_mod.canonical_url(url)
        if canon in seen:
            continue
        seen.add(canon)
        existing = led.get_posting(url)
        if existing and led.is_handled(existing["id"], lane):
            continue
        if not existing:
            employer = cand.get("employer") or ledger_mod.employer_from_url(url)
            dup = led.find_duplicate(employer, cand.get("title"), cand.get("location"))
            if dup and (led.is_handled(dup["id"], lane) or dup["status"] == "LIVE"):
                continue
        out.append(url)
    return out


def ingest(led, candidates, *, lane=None, policy=None, profile=None, fetcher=None, receipts=None,
           now=None, params=None, workers=1, per_host=None):
    """Run candidates through gate -> dedup -> preflight -> score -> ledger. Returns {run_id, counts, items}.

    workers > 1: the network fetches run concurrently first (bounded, per-host capped, one Ashby board
    download per org); every decision, ledger write and receipt then happens in input order on this
    thread, so the outcome and the receipt chain order are the same as a sequential run."""
    from . import concurrency
    filters = (led.get_lane(lane) or {}).get("filters", {}) if lane else {}
    policy = policy or preflight.load_policy(filters.get("policy"))
    fetcher = fetcher or liveness.UrllibFetcher()
    board_cache = concurrency.SingleFlightCache()  # one Ashby board download per org per run
    prefetched = {}
    if workers and workers > 1:
        urls = _prefetch_urls(led, candidates, lane)
        verdicts = concurrency.classify_many(urls, fetcher=fetcher, workers=workers,
                                             per_host=per_host or concurrency.DEFAULT_PER_HOST, board_cache=board_cache)
        prefetched = dict(zip(urls, verdicts))
    run_id = led.start_run("ingest", lane, params or {"candidates": len(candidates)}, now=now)
    counts, items, seen = {}, [], set()

    def bump(k):
        counts[k] = counts.get(k, 0) + 1

    def skip(url, why, posting_id=None):
        bump(why)
        items.append({"url": url, "action": why, "posting_id": posting_id})

    for cand in candidates:
        url = cand["url"]
        canon = ledger_mod.canonical_url(url)
        if canon in seen:
            bump("duplicate_in_run")
            continue
        seen.add(canon)
        existing = led.get_posting(url)
        if existing and led.is_handled(existing["id"], lane):
            skip(canon, "already_applied", existing["id"])  # no fetch: the ledger already knows the answer
            continue
        employer = cand.get("employer") or (existing or {}).get("employer") or ledger_mod.employer_from_url(url)
        if not existing:
            dup = led.find_duplicate(employer, cand.get("title"), cand.get("location"))
            if dup and (led.is_handled(dup["id"], lane) or dup["status"] == "LIVE"):
                skip(canon, "already_applied" if led.is_handled(dup["id"], lane) else "duplicate", dup["id"])
                continue

        v, rc = verify_url(url, fetcher=fetcher, receipts=receipts, source=cand.get("source", "ingest"),
                           query=cand.get("query"), expected_title=None, now=now, board_cache=board_cache,
                           verdict=prefetched.get(url))
        raw = {"live_reason": v.reason, "receipt_hash": rc["receipt_hash"] if rc else None}
        title = metadata.strip_site_suffix(v.title, employer) or cand.get("title")
        if not v.live:
            pid, created = led.upsert_posting(url, employer=employer, title=title,
                                              location=cand.get("location") or v.location,
                                              status=v.status, source=cand.get("source"), verified=True, raw=raw, now=now)
            bump("not_live")
            bump(v.status.lower())
            items.append({"url": canon, "action": "recorded_not_live", "status": v.status, "posting_id": pid})
            continue

        if not existing:  # page title may reveal a duplicate the search-hit title did not
            dup = led.find_duplicate(employer, title, cand.get("location") or v.location or _extract_location(v.structured))
            if dup:
                skip(canon, "already_applied" if led.is_handled(dup["id"], lane) else "duplicate", dup["id"])
                continue
        text = v.structured or v.text
        pre, prc = preflight.run(url, text, receipts=receipts, policy=policy, title=title,
                                 work_mode=cand.get("work_mode") or v.work_mode, now=now)
        cov = scorer.score_posting(text, profile) if profile is not None else None
        raw.update({"text": text[:ledger_mod.MAX_STORED_TEXT], "preflight_receipt_hash": prc["receipt_hash"] if prc else None,
                    "preflight_reasons": pre["reasons"], "route": pre["route"],
                    "coverage": {"score": cov["score"], "counts": cov["counts"], "gaps": cov["gaps"]} if cov else None})
        pid, created = led.upsert_posting(
            url, employer=employer, title=title, location=cand.get("location") or v.location or _extract_location(text),
            work_mode=pre["work_mode"], ats_type=pre["ats"], status="LIVE", preflight_verdict=pre["verdict"],
            coverage_score=cov["score"] if cov else None, source=cand.get("source"), verified=True, raw=raw, now=now)
        bump("new" if created else "updated")
        bump("preflight_" + pre["verdict"].lower())
        items.append({"url": canon, "action": "new" if created else "updated", "status": "LIVE", "posting_id": pid,
                      "preflight": pre["verdict"], "route": pre["route"],
                      "coverage_score": cov["score"] if cov else None, "receipt_hash": raw["receipt_hash"]})
    head = None
    if receipts is not None and os.path.exists(receipts.path):
        from .receipts import _last_hash
        head = _last_hash(receipts.path)
    led.finish_run(run_id, counts, receipt_head=head, now=now)
    return {"run_id": run_id, "lane": lane, "counts": counts, "items": items, "receipt_head": head}


def _posting_text(posting):
    return (posting.get("raw") or {}).get("text") or ""


def preflight_target(led, ref, *, policy=None, fetcher=None, receipts=None, now=None):
    """Pre-flight a ledger id or a URL. Uses stored text for ledger postings; fetches otherwise."""
    policy = policy or preflight.load_policy()
    posting = led.get_posting(ref)
    if posting is not None and _posting_text(posting):
        url, text, title, mode = posting["canonical_url"], _posting_text(posting), posting["title"], posting["work_mode"]
    elif posting is None and isinstance(ref, str) and re.match(r"https?://", ref):
        v = liveness.classify(ref, fetcher=fetcher or liveness.UrllibFetcher())
        if not v.live:
            raise RuntimeError(f"posting is not live ({v.status}: {v.reason}); pre-flight needs a live page")
        url, text, title, mode = ref, v.structured or v.text, v.title, v.work_mode
    else:
        raise KeyError(f"no stored text for {ref!r}; run `ingest` first or pass a live URL")
    result, rc = preflight.run(url, text, receipts=receipts, policy=policy, title=title, work_mode=mode, now=now)
    if posting is not None:
        led.upsert_posting(url, preflight_verdict=result["verdict"], ats_type=result["ats"],
                           work_mode=result["work_mode"], now=now)
    result["receipt_hash"] = rc["receipt_hash"] if rc else None
    result["posting_id"] = posting["id"] if posting else None
    return result


def score_target(led, ref, profile, *, now=None):
    posting = led.get_posting(ref)
    if posting is None:
        raise KeyError(f"no such posting in ledger: {ref!r}")
    if not _posting_text(posting):
        raise KeyError(f"posting {posting['id']} has no stored text to score")
    res = scorer.score_posting(_posting_text(posting), profile)
    led.upsert_posting(posting["canonical_url"], coverage_score=res["score"], now=now)
    res["posting_id"] = posting["id"]
    return res
