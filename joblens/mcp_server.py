"""Minimal MCP server (JSON-RPC 2.0 over stdio, newline-delimited), stdlib only.

Tools: joblens_check_url, joblens_search, joblens_verify_receipts.
Run:  python3 -m joblens mcp
"""
import json
import os
import sys

from . import __version__, pipeline, receipts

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
]


def _log():
    return receipts.ReceiptLog(os.environ.get("JOBLENS_RECEIPTS", pipeline.DEFAULT_RECEIPTS))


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
    raise KeyError(name)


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
