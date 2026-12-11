"""Append-only JSONL provenance receipts.

One line per verified/ingested listing: source, timestamp, query, live-check
status, and a SHA-256 of the content that was checked. Each line also carries
the previous line's hash (`prev`) and its own hash (`receipt_hash`), so edits,
deletions, or reordering of earlier lines are detectable with `verify_file`.
"""
import hashlib
import json
import os
from datetime import datetime, timezone

GENESIS = "0" * 64


def sha256_text(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _seal(body, prev):
    body = dict(body)
    body["prev"] = prev
    body["receipt_hash"] = sha256_text(_canonical(body))
    return body


def _last_hash(path):
    if not os.path.exists(path):
        return GENESIS
    last = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                last = line
    if last is None:
        return GENESIS
    return json.loads(last)["receipt_hash"]


class ReceiptLog:
    def __init__(self, path):
        self.path = path

    def append(self, *, url, status, source, query=None, content_hash=None,
               http_status=None, final_url=None, reason=None, title=None, now=None):
        body = {
            "ts": now or utc_now(),
            "url": url,
            "final_url": final_url,
            "source": source,
            "query": query,
            "status": status,
            "http_status": http_status,
            "reason": reason,
            "title": title,
            "content_sha256": content_hash,
        }
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        receipt = _seal(body, _last_hash(self.path))
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(_canonical(receipt) + "\n")
        return receipt


def verify_file(path):
    """Return (ok, count, errors). Checks every line's own hash and the chain."""
    errors = []
    prev = GENESIS
    count = 0
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            count += 1
            try:
                rec = json.loads(line)
            except ValueError:
                errors.append(f"line {n}: not valid JSON")
                continue
            claimed = rec.pop("receipt_hash", None)
            if rec.get("prev") != prev:
                errors.append(f"line {n}: chain broken (prev mismatch)")
            if sha256_text(_canonical(rec)) != claimed:
                errors.append(f"line {n}: receipt_hash does not match contents")
            prev = claimed or prev
    return (not errors, count, errors)
