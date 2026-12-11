"""Firecrawl / local Fire-stack adapter (search + scrape), stdlib only.

Config comes from the environment only — nothing is hardcoded:
  FIRECRAWL_BASE_URL     default https://api.firecrawl.dev ; set to e.g.
                         http://localhost:3002 for a self-hosted Fire-stack
  FIRECRAWL_API_KEY      optional for self-hosted, required for the cloud API
  FIRECRAWL_API_VERSION  v1 (default) or v2
When neither a key nor a custom base URL is set the adapter reports itself
unconfigured and JobLens falls back to its plain-HTTP fetcher.
"""
import json
import os
import urllib.error
import urllib.request

from .liveness import FetchResult, UrllibFetcher

DEFAULT_BASE = "https://api.firecrawl.dev"


class FirecrawlError(Exception):
    pass


class FirecrawlClient:
    def __init__(self, base_url=None, api_key=None, version=None, timeout=60, http=None):
        self.base_url = (base_url or os.environ.get("FIRECRAWL_BASE_URL") or DEFAULT_BASE).rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("FIRECRAWL_API_KEY")
        self.version = version or os.environ.get("FIRECRAWL_API_VERSION") or "v1"
        self.timeout = timeout
        self._http = http or self._urllib_post

    @classmethod
    def from_env(cls, **kw):
        return cls(**kw)

    @property
    def configured(self):
        return bool(self.api_key) or self.base_url != DEFAULT_BASE

    def _urllib_post(self, url, payload, headers, timeout):
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                body = {}
            return e.code, body
        except Exception as e:
            raise FirecrawlError(f"{type(e).__name__}: {e}")

    def _post(self, path, payload):
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        status, body = self._http(f"{self.base_url}/{self.version}/{path}", payload, headers, self.timeout)
        if status >= 400 or not isinstance(body, dict) or body.get("success") is False:
            msg = (body or {}).get("error") if isinstance(body, dict) else None
            raise FirecrawlError(f"Firecrawl {path} failed: HTTP {status} {msg or ''}".strip())
        return body

    def search(self, query, limit=10):
        """Return [{url, title, description}] from either v1 (data list) or v2 (data.web) shapes."""
        body = self._post("search", {"query": query, "limit": limit})
        data = body.get("data")
        if isinstance(data, dict):
            data = data.get("web") or []
        out = []
        for item in data or []:
            url = item.get("url")
            if url:
                out.append({"url": url, "title": item.get("title"), "description": item.get("description")})
        return out

    def scrape(self, url):
        body = self._post("scrape", {"url": url, "formats": ["markdown"]})
        data = body.get("data") or {}
        meta = data.get("metadata") or {}
        return {
            "markdown": data.get("markdown") or "",
            "status_code": meta.get("statusCode"),
            "final_url": meta.get("url") or meta.get("sourceURL") or url,
            "title": meta.get("title"),
        }


class FirecrawlFetcher:
    """Liveness fetcher backed by Firecrawl scrape (handles JS-rendered ATS pages),
    falling back to plain HTTP if Firecrawl errors."""

    def __init__(self, client, fallback=None):
        self.client = client
        self.fallback = fallback or UrllibFetcher()

    def fetch_json(self, url):
        """Public JSON APIs (e.g. Ashby's posting API) are fetched directly; no rendering is needed."""
        return getattr(self.fallback, "fetch_json", self.fallback.fetch)(url)

    def fetch(self, url):
        try:
            r = self.client.scrape(url)
        except FirecrawlError:
            return self.fallback.fetch(url)
        text = r["markdown"]
        if r.get("title"):
            text = f"<title>{r['title']}</title>\n{text}"
        return FetchResult(r["status_code"] or 200, r["final_url"], text)
