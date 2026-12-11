"""Bounded concurrent fetching (stdlib only).

* `HostLimiter` caps in-flight requests per host on top of the global worker pool.
* `LimitedFetcher` wraps any fetcher (`fetch` / `fetch_json`) with that cap.
* `SingleFlightCache` makes concurrent callers share one download per key (one Ashby board per org,
  one Greenhouse/Lever/Ashby board per discovery sync) and never caches a failure.
* `classify_many` gates many URLs concurrently and returns verdicts in input order, so everything
  written afterwards (ledger rows, hash-chained receipts) is written in a deterministic order by the
  caller's single thread.
"""
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

DEFAULT_WORKERS = 12
DEFAULT_PER_HOST = 6


class HostLimiter:
    def __init__(self, per_host=DEFAULT_PER_HOST):
        self.per_host = max(1, int(per_host))
        self._lock = threading.Lock()
        self._sems = {}

    def sem(self, url):
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        with self._lock:
            s = self._sems.get(host)
            if s is None:
                s = self._sems[host] = threading.BoundedSemaphore(self.per_host)
            return s


class LimitedFetcher:
    """Same interface as the wrapped fetcher; each request holds its host's semaphore."""

    def __init__(self, inner, limiter=None):
        self.inner = inner
        self.limiter = limiter or HostLimiter()

    def fetch(self, url):
        with self.limiter.sem(url):
            return self.inner.fetch(url)

    def fetch_json(self, url, *args, **kw):
        getter = getattr(self.inner, "fetch_json", None)
        with self.limiter.sem(url):
            return getter(url, *args, **kw) if getter else self.inner.fetch(url)


class SingleFlightCache:
    """Thread-safe memo: the first caller for a key fetches, concurrent callers wait for its result.
    Results for which `keep(result)` is false (failures) are handed to the waiters but not stored."""

    def __init__(self):
        self._lock = threading.Lock()
        self._done = {}
        self._inflight = {}

    def __contains__(self, key):
        with self._lock:
            return key in self._done

    def __len__(self):
        with self._lock:
            return len(self._done)

    def get_or_fetch(self, key, fn, keep=lambda r: True):
        with self._lock:
            if key in self._done:
                return self._done[key]
            slot = self._inflight.get(key)
            leader = slot is None
            if leader:
                slot = self._inflight[key] = {"event": threading.Event(), "result": None}
        if not leader:
            slot["event"].wait()
            return slot["result"]
        try:
            result = fn()
        except Exception as e:  # hand the failure to waiters as a value, never leave them hanging
            result = e
        with self._lock:
            slot["result"] = result
            if not isinstance(result, Exception) and keep(result):
                self._done[key] = result
            del self._inflight[key]
        slot["event"].set()
        if isinstance(result, Exception):
            raise result
        return result


def run_ordered(fn, items, workers=DEFAULT_WORKERS):
    """[fn(x) for x in items], computed with up to `workers` threads, results in input order."""
    items = list(items)
    workers = max(1, int(workers or 1))
    if workers == 1 or len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


def classify_many(urls, fetcher=None, workers=DEFAULT_WORKERS, per_host=DEFAULT_PER_HOST, expected_title=None,
                  board_cache=None):
    """Live-gate `urls` concurrently; returns [Verdict] in input order. Duplicate URLs are fetched once."""
    from . import liveness
    fetcher = fetcher or liveness.UrllibFetcher()
    limited = LimitedFetcher(fetcher, HostLimiter(per_host)) if workers and workers > 1 else fetcher
    cache = board_cache if board_cache is not None else SingleFlightCache()
    unique = list(dict.fromkeys(urls))
    verdicts = run_ordered(lambda u: liveness.classify(u, fetcher=limited, expected_title=expected_title, board_cache=cache),
                           unique, workers)
    by_url = dict(zip(unique, verdicts))
    return [by_url[u] for u in urls]
