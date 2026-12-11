"""Search -> live gate -> receipts -> live-only feed."""
import json
import os

from . import liveness
from .firecrawl import FirecrawlClient, FirecrawlFetcher
from .receipts import ReceiptLog, sha256_text, utc_now

DEFAULT_RECEIPTS = os.path.join("data", "receipts.jsonl")


def make_fetcher(client=None):
    client = client or FirecrawlClient.from_env()
    if client.configured:
        return FirecrawlFetcher(client), client
    return liveness.UrllibFetcher(), client


def verify_url(url, *, fetcher=None, receipts=None, source="manual", query=None, expected_title=None, now=None):
    """Gate one URL; write a receipt for every outcome (live or not)."""
    v = liveness.classify(url, fetcher=fetcher, expected_title=expected_title)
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
