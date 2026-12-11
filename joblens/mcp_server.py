"""Minimal MCP server (JSON-RPC 2.0 over stdio, newline-delimited), stdlib only.

Tools: joblens_check_url, joblens_search, joblens_verify_receipts (stateless); the unified,
ledger-backed joblens_ingest_and_verify, joblens_preflight, joblens_score, joblens_ledger_status
(database: arg `db`, else $JOBLENS_DB, else ./jobs.db); discovery joblens_discover_boards,
joblens_search_discovered (index: arg `index`, else $JOBLENS_INDEX, else ./discover.db); public job-board
scraping joblens_scrape_jobs; and the
human-gated joblens_tailor, joblens_prep_apply (never submits anything).
Run:  python3 -m joblens mcp
"""
import json
import os
import sys

from . import __version__, discover, scrape, ledger as ledger_mod, pipeline, preflight, receipts, scorer, tailor

PROTOCOL = "2024-11-05"
TOOLS = [
    {"name": "joblens_check_url",
     "description": "Check whether a job posting URL is still live (404/closed/expired gate). Writes a provenance receipt.",
     "inputSchema": {"type": "object", "properties": {
         "url": {"type": "string"}, "expected_title": {"type": "string"}}, "required": ["url"]}},
    {"name": "joblens_search",
     "description": "Search for postings via Firecrawl (FIRECRAWL_BASE_URL / FIRECRAWL_API_KEY) and return only live ones; rejected hits are listed with reasons.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"}, "limit": {"type": "integer", "default": 10}}, "required": ["query"]}},
    {"name": "joblens_verify_receipts",
     "description": "Verify the hash chain of a receipts.jsonl file.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
    {"name": "joblens_ingest_and_verify",
     "description": "Unified pipeline: source (Firecrawl queries, URLs, or a JSON file) -> live-only gate -> ledger dedup (already-applied roles are skipped) -> ATS pre-flight -> coverage score -> jobs.db upsert + receipts.",
     "inputSchema": {"type": "object", "properties": {
         "queries": {"type": "array", "items": {"type": "string"}}, "urls": {"type": "array", "items": {"type": "string"}},
         "file": {"type": "string"}, "lane": {"type": "string"}, "limit": {"type": "integer", "default": 10},
         "profile": {"description": "candidate profile object or path to JSON"},
         "policy": {"type": "object", "description": "pre-flight policy overrides"}, "db": {"type": "string"},
         "workers": {"type": "integer", "default": 8, "description": "concurrent fetches (1 = sequential)"}}}},
    {"name": "joblens_preflight",
     "description": "Evaluate a ledger posting id or a live URL against the hard-stop policy. Returns PASS / HARD_STOP / MANUAL_REVIEW with every triggered rule, and writes a receipt.",
     "inputSchema": {"type": "object", "properties": {
         "target": {"type": "string"}, "policy": {"type": "object"}, "db": {"type": "string"}}, "required": ["target"]}},
    {"name": "joblens_score",
     "description": "Per-requirement coverage (matched / partial / missing, 0..100, gap list) of a ledger posting against a candidate profile.",
     "inputSchema": {"type": "object", "properties": {
         "posting_id": {"type": "string"}, "profile": {"description": "profile object or path to JSON"}, "db": {"type": "string"}},
         "required": ["posting_id", "profile"]}},
    {"name": "joblens_ledger_status",
     "description": "Ledger summary: counts by status/preflight/application, lanes, and the verified-live active set (already-applied roles excluded).",
     "inputSchema": {"type": "object", "properties": {"lane": {"type": "string"}, "db": {"type": "string"}}}},
    {"name": "joblens_discover_boards",
     "description": "Sync public Greenhouse / Lever / Ashby job boards (built-in starter registry or a JSON/CSV list) into the local SQLite FTS5 index. Conditional requests (ETag / If-Modified-Since): unchanged boards cost a 304.",
     "inputSchema": {"type": "object", "properties": {
         "boards": {"description": "'builtin', a path to a JSON/CSV list, or an array of {ats, slug, company} / 'ats:slug'"},
         "index": {"type": "string"}, "workers": {"type": "integer", "default": 24},
         "content": {"type": "boolean", "default": False}, "force": {"type": "boolean", "default": False}}}},
    {"name": "joblens_search_discovered",
     "description": "Full-text search (FTS5, bm25) of the local discovery index; deduped by employer|title|location; postings already applied to in the ledger are excluded. apply_preflight=true sends hits through the live gate + pre-flight + ledger.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"}, "limit": {"type": "integer", "default": 10}, "ats": {"type": "string"},
         "index": {"type": "string"}, "db": {"type": "string"}, "lane": {"type": "string"},
         "include_applied": {"type": "boolean", "default": False}, "apply_preflight": {"type": "boolean", "default": False},
         "profile": {"description": "profile object or path (scoring when apply_preflight)"}}, "required": ["query"]}},
    {"name": "joblens_scrape_jobs",
     "description": "Keyword + location search across public job boards (Remotive, Remote OK, Arbeitnow, Jobicy, Himalayas, HN Who is hiring, the local 7-ATS discovery index, and LinkedIn's unauthenticated public guest search). LinkedIn is rate-limited and its robots.txt / User Agreement restrict scraping; drop it via `sources` if undesired. Per-source status (ok / blocked / rate_limited / error) never sinks the run; rows are deduped across boards by URL and (employer, title); applied roles are skipped; one SCRAPE receipt per source. Indeed is not scraped (bot wall).",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"}, "location": {"type": "string"}, "remote": {"type": "boolean", "default": False},
         "sources": {"type": "array", "items": {"type": "string"}}, "limit": {"type": "integer", "default": 50},
         "index": {"type": "string"}, "db": {"type": "string"}, "lane": {"type": "string"},
         "ingest": {"type": "boolean", "default": False, "description": "write rows into the FTS5 discovery index"}},
         "required": ["query"]}},
    {"name": "joblens_tailor",
     "description": "Tailoring Brief for a verified LIVE ledger posting: matched / partial / missing requirement lines, prioritized keyword gaps, bullet-alignment map against the profile's projects/experience, pre-flight summary, optional LLM prompt block. Deterministic.",
     "inputSchema": {"type": "object", "properties": {
         "posting_id": {"type": "string"}, "profile": {"description": "profile object or path"},
         "export_prompt": {"type": "boolean", "default": False}, "format": {"type": "string", "enum": ["json", "markdown"]},
         "db": {"type": "string"}}, "required": ["posting_id", "profile"]}},
    {"name": "joblens_prep_apply",
     "description": "ATS Application-Fill Packet (Greenhouse/Lever/Ashby standard fields, role questions, human checklist). Refuses CLOSED / EXPIRED / NOT_FOUND / non-LIVE, pre-flight HARD_STOP, or already-applied postings unless force=true; writes a hash-chained PREP_APPLY receipt; never submits anything.",
     "inputSchema": {"type": "object", "properties": {
         "posting_id": {"type": "string"}, "profile": {"description": "profile object or path"},
         "force": {"type": "boolean", "default": False}, "lane": {"type": "string"}, "db": {"type": "string"}},
         "required": ["posting_id", "profile"]}},
]


def _log():
    return receipts.ReceiptLog(os.environ.get("JOBLENS_RECEIPTS", pipeline.DEFAULT_RECEIPTS))


def _ledger(args):
    return ledger_mod.Ledger(args.get("db") or os.environ.get("JOBLENS_DB", pipeline.DEFAULT_DB))


def _index(args):
    return discover.Index(args.get("index") or os.environ.get("JOBLENS_INDEX", discover.DEFAULT_INDEX))


def _policy(args, lane_filters=None):
    base = dict((lane_filters or {}).get("policy") or {})
    base.update(args.get("policy") or {})
    return preflight.load_policy(base)


def call_tool(name, args, fetcher=None, client=None):
    if name == "joblens_check_url":
        if fetcher is None:
            fetcher, _ = pipeline.make_fetcher()
        v, rc = pipeline.verify_url(args["url"], fetcher=fetcher, receipts=_log(), source="mcp",
                                    expected_title=args.get("expected_title"))
        return {"url": v.url, "status": v.status, "live": v.live, "reason": v.reason,
                "http_status": v.http_status, "receipt_hash": rc["receipt_hash"]}
    if name == "joblens_search":
        return pipeline.search_and_verify(args["query"], client=client, fetcher=fetcher,
                                          receipts=_log(), limit=int(args.get("limit", 10)))
    if name == "joblens_verify_receipts":
        ok, n, errs = receipts.verify_file(args.get("path") or _log().path)
        return {"ok": ok, "receipts": n, "errors": errs}
    if name == "joblens_discover_boards":
        b = args.get("boards") or "builtin"
        boards = [x for x in map(discover._norm_board, b) if x] if isinstance(b, list) else discover.load_boards(b)
        ix = _index(args)
        try:
            return discover.sync(ix, boards, workers=int(args.get("workers", 24)), content=bool(args.get("content")),
                                 force=bool(args.get("force")))
        finally:
            ix.close()
    if name == "joblens_search_discovered":
        ix, led = _index(args), _ledger(args)
        try:
            res = discover.search(ix, args["query"], limit=int(args.get("limit", 10)), ats=args.get("ats"), led=led,
                                  lane=args.get("lane"), include_handled=bool(args.get("include_applied")))
            if args.get("apply_preflight"):
                if fetcher is None:
                    fetcher, _ = pipeline.make_fetcher()
                prof = args.get("profile")
                res["ingest"] = pipeline.ingest(led, discover.to_candidates(res["hits"]), lane=args.get("lane"),
                                                policy=_policy(args), profile=scorer.load_profile(prof) if prof else None,
                                                fetcher=fetcher, receipts=_log(), workers=8,
                                                params={"discover_query": args["query"], "via": "mcp"})
            return res
        finally:
            ix.close()
            led.close()
    if name == "joblens_scrape_jobs":
        led = _ledger(args)
        ix_path = args.get("index") or os.environ.get("JOBLENS_INDEX", discover.DEFAULT_INDEX)
        try:
            res = scrape.scrape(args["query"], location=args.get("location"), remote=bool(args.get("remote")),
                                sources=args.get("sources") or scrape.DEFAULT_SOURCES, limit=int(args.get("limit", 50)),
                                led=led, lane=args.get("lane"), receipts=_log(), index_path=ix_path)
            if args.get("ingest"):
                ix = discover.Index(ix_path)
                try:
                    res["indexed"] = scrape.index_rows(ix, res["rows"])
                finally:
                    ix.close()
            return res
        finally:
            led.close()
    if name in ("joblens_tailor", "joblens_prep_apply"):
        led = _ledger(args)
        try:
            prof = scorer.load_profile(args["profile"])
            if name == "joblens_tailor":
                brief = tailor.tailor(led, args["posting_id"], prof, export_prompt=bool(args.get("export_prompt")))
                return {"markdown": tailor.brief_markdown(brief)} if args.get("format") == "markdown" else brief
            try:
                return tailor.prep_apply(led, args["posting_id"], prof, receipts=_log(), force=bool(args.get("force")),
                                         lane=args.get("lane") or "")
            except tailor.PrepApplyRefused as e:
                return {"refused": True, "reasons": e.reasons, "receipt_hash": e.receipt["receipt_hash"] if e.receipt else None,
                        "submitted": False}
        finally:
            led.close()
    if name in ("joblens_ingest_and_verify", "joblens_preflight", "joblens_score", "joblens_ledger_status"):
        led = _ledger(args)
        try:
            return _ledger_tool(name, args, led, fetcher, client)
        finally:
            led.close()
    raise KeyError(name)


def _ledger_tool(name, args, led, fetcher, client):
    if name == "joblens_ledger_status":
        return led.summary(args.get("lane"))
    if name == "joblens_score":
        return pipeline.score_target(led, args["posting_id"], scorer.load_profile(args["profile"]))
    if name == "joblens_preflight":
        if fetcher is None:
            fetcher, _ = pipeline.make_fetcher()
        return pipeline.preflight_target(led, args["target"], policy=_policy(args), fetcher=fetcher, receipts=_log())
    lane = args.get("lane")
    lane_row = led.get_lane(lane) if lane else None
    if lane and lane_row is None:
        raise ValueError(f"unknown lane {lane!r}")
    filters = (lane_row or {}).get("filters", {})
    queries = args.get("queries") or ([] if args.get("urls") or args.get("file") else filters.get("queries", []))
    if not (queries or args.get("urls") or args.get("file")):
        raise ValueError("no sources: pass queries, urls or file (or a lane with `queries`)")
    prof = args.get("profile") or filters.get("profile")
    if fetcher is None:
        fetcher, client_default = pipeline.make_fetcher(client)
        client = client or client_default
    cands = pipeline.collect_candidates(queries=queries, urls=args.get("urls") or [],
                                        files=[args["file"]] if args.get("file") else [],
                                        client=client, limit=int(args.get("limit", 10)))
    return pipeline.ingest(led, cands, lane=lane, policy=_policy(args, filters),
                           profile=scorer.load_profile(prof) if prof else None, fetcher=fetcher, receipts=_log(),
                           params={"queries": queries, "lane": lane, "via": "mcp"}, workers=int(args.get("workers", 8)))


def handle(msg, fetcher=None, client=None):
    """Handle one JSON-RPC message; returns a response dict or None for notifications."""
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None  # notification (e.g. notifications/initialized)

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "joblens", "version": __version__}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            result = call_tool(params.get("name"), params.get("arguments") or {}, fetcher, client)
            return ok({"content": [{"type": "text", "text": json.dumps(result)}], "isError": False})
        except KeyError as e:
            return err(-32602, f"unknown tool or missing argument: {e}")
        except Exception as e:
            return ok({"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
    return err(-32601, f"method not found: {method}")


def serve(stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            resp = handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
