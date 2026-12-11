"""JobLens command line: check, search, verify-receipts, mcp."""
import argparse
import json
import sys

from . import pipeline, receipts


def main(argv=None):
    p = argparse.ArgumentParser(prog="joblens", description="Is this job posting still real?")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="live-gate one or more posting URLs")
    c.add_argument("urls", nargs="+")
    c.add_argument("--title", help="expected job title (must appear on the page)")
    c.add_argument("--receipts", default=pipeline.DEFAULT_RECEIPTS)

    s = sub.add_parser("search", help="Firecrawl search, then live-gate every hit")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--receipts", default=pipeline.DEFAULT_RECEIPTS)
    s.add_argument("--out", help="write a live-only feed JSON here")

    v = sub.add_parser("verify-receipts", help="verify a receipts.jsonl hash chain")
    v.add_argument("path", nargs="?", default=pipeline.DEFAULT_RECEIPTS)

    sub.add_parser("mcp", help="run the MCP stdio server")

    a = p.parse_args(argv)
    if a.cmd == "mcp":
        from .mcp_server import serve
        serve()
        return 0
    if a.cmd == "verify-receipts":
        ok, n, errs = receipts.verify_file(a.path)
        print(json.dumps({"ok": ok, "receipts": n, "errors": errs}))
        return 0 if ok else 1

    log = receipts.ReceiptLog(a.receipts)
    if a.cmd == "check":
        fetcher, _ = pipeline.make_fetcher()
        worst = 0
        for url in a.urls:
            verdict, rc = pipeline.verify_url(url, fetcher=fetcher, receipts=log, source="cli",
                                              expected_title=a.title)
            print(json.dumps({"url": url, "status": verdict.status, "reason": verdict.reason,
                              "receipt_hash": rc["receipt_hash"]}))
            worst = worst or (0 if verdict.live else 2)
        return worst
    if a.cmd == "search":
        try:
            res = pipeline.search_and_verify(a.query, receipts=log, limit=a.limit)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 3
        if a.out:
            pipeline.write_feed(res, a.out)
        print(json.dumps(res, indent=1))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
