"""JobLens command line: one surface over the whole pipeline.

  init, ingest, search, check, preflight, score, applied, lane, export-feed,
  export-digest, status, verify-receipts, mcp

Settings precedence: flag > env (JOBLENS_DB / JOBLENS_RECEIPTS) > joblens.json > default.
"""
import argparse
import json
import os
import sys

from . import ledger as ledger_mod, pipeline, preflight, receipts, scorer


def _settings(a):
    cfg = pipeline.load_config(getattr(a, "config", None))
    db = getattr(a, "db", None) or os.environ.get("JOBLENS_DB") or cfg.get("db") or pipeline.DEFAULT_DB
    rcp = getattr(a, "receipts", None) or os.environ.get("JOBLENS_RECEIPTS") or cfg.get("receipts") or pipeline.DEFAULT_RECEIPTS
    return cfg, db, rcp


def _policy(a, cfg, lane_filters=None):
    base = dict(cfg.get("policy") or {})
    base.update((lane_filters or {}).get("policy") or {})
    if getattr(a, "policy", None):
        with open(a.policy, encoding="utf-8") as f:
            base.update(json.load(f))
    return preflight.load_policy(base)


def _emit(obj):
    print(json.dumps(obj, indent=1))


def build_parser():
    p = argparse.ArgumentParser(prog="joblens", description="Job pipeline: source, verify live, dedup, pre-flight, score, record.")
    p.add_argument("--config", help="config file (default ./joblens.json if present)")
    p.add_argument("--db", help="ledger path (default jobs.db)")
    p.add_argument("--receipts", help="receipts path (default data/receipts.jsonl)")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("init", help="create jobs.db plus sample generic config and profile")
    i.add_argument("dir", nargs="?", default=".")

    g = sub.add_parser("ingest", help="source -> live gate -> dedup -> pre-flight -> score -> ledger")
    g.add_argument("--query", action="append", default=[], help="Firecrawl search query (repeatable)")
    g.add_argument("--url", action="append", default=[], help="posting URL (repeatable)")
    g.add_argument("--file", action="append", default=[], help="JSON file of postings [{url,title,employer,...}]")
    g.add_argument("--lane")
    g.add_argument("--limit", type=int, default=10)
    g.add_argument("--profile", help="candidate profile JSON for coverage scoring")
    g.add_argument("--policy", help="pre-flight policy JSON")

    c = sub.add_parser("check", help="live-gate one or more posting URLs (no ledger)")
    c.add_argument("urls", nargs="+")
    c.add_argument("--title", help="expected job title (must appear on the page)")
    c.add_argument("--receipts", default=argparse.SUPPRESS, help=argparse.SUPPRESS)  # v2.0 position, still accepted

    s = sub.add_parser("search", help="Firecrawl search, then live-gate every hit (add --ledger to record in jobs.db)")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--out", help="write a live-only feed JSON here")
    s.add_argument("--receipts", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    s.add_argument("--ledger", action="store_true", help="run through the full ledger-backed pipeline instead")
    s.add_argument("--lane")
    s.add_argument("--profile")
    s.add_argument("--policy")

    f = sub.add_parser("preflight", help="evaluate a ledger id or URL against the hard-stop policy")
    f.add_argument("target")
    f.add_argument("--policy")

    sc = sub.add_parser("score", help="per-requirement coverage of a ledger posting vs a profile")
    sc.add_argument("posting_id")
    sc.add_argument("--profile", required=True)

    ap = sub.add_parser("applied", help="record an application in the ledger")
    ap.add_argument("target", help="ledger id or posting URL")
    ap.add_argument("--lane", default="")
    ap.add_argument("--status", default="APPLIED")
    ap.add_argument("--confirmation")
    ap.add_argument("--notes")

    ln = sub.add_parser("lane", help="manage lanes (search profiles)")
    ls = ln.add_subparsers(dest="lane_cmd", required=True)
    la = ls.add_parser("add")
    la.add_argument("name")
    la.add_argument("--description")
    la.add_argument("--filters-json", default="{}", help='e.g. \'{"include_keywords":["data"],"work_modes":["remote"]}\'')
    ls.add_parser("list")

    ef = sub.add_parser("export-feed", help="derived live-only feed JSON from the ledger")
    ef.add_argument("--out", required=True)
    ef.add_argument("--lane")

    ed = sub.add_parser("export-digest", help="derived markdown digest of unhandled live postings")
    ed.add_argument("--out")
    ed.add_argument("--lane")
    ed.add_argument("--new-only", action="store_true")

    st = sub.add_parser("status", help="ledger summary and the verified-live active set")
    st.add_argument("--lane")

    v = sub.add_parser("verify-receipts", help="verify a receipts.jsonl hash chain")
    v.add_argument("path", nargs="?")

    sub.add_parser("mcp", help="run the MCP stdio server")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    cfg, db, rcp = _settings(a)

    if a.cmd == "mcp":
        from .mcp_server import serve
        serve()
        return 0
    if a.cmd == "init":
        _emit(pipeline.init_workspace(a.dir, db=None if db == pipeline.DEFAULT_DB else db))
        return 0
    if a.cmd == "verify-receipts":
        ok, n, errs = receipts.verify_file(a.path or rcp)
        print(json.dumps({"ok": ok, "receipts": n, "errors": errs}))
        return 0 if ok else 1
    if a.cmd == "check":
        log = receipts.ReceiptLog(rcp)
        fetcher, _ = pipeline.make_fetcher()
        worst = 0
        for url in a.urls:
            verdict, rc = pipeline.verify_url(url, fetcher=fetcher, receipts=log, source="cli", expected_title=a.title)
            print(json.dumps({"url": url, "status": verdict.status, "reason": verdict.reason,
                              "receipt_hash": rc["receipt_hash"]}))
            worst = worst or (0 if verdict.live else 2)
        return worst
    if a.cmd == "search" and not a.ledger:
        log = receipts.ReceiptLog(rcp)
        try:
            res = pipeline.search_and_verify(a.query, receipts=log, limit=a.limit)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 3
        if a.out:
            pipeline.write_feed(res, a.out)
        _emit(res)
        return 0

    led = ledger_mod.Ledger(db)
    try:
        return _ledger_cmd(a, cfg, led, rcp)
    except (RuntimeError, KeyError, ValueError) as e:
        print(f"error: {e.args[0] if e.args else e}", file=sys.stderr)
        return 3
    finally:
        led.close()


def _ledger_cmd(a, cfg, led, rcp):
    log = receipts.ReceiptLog(rcp)
    if a.cmd in ("ingest", "search"):
        lane = a.lane
        lane_row = led.get_lane(lane) if lane else None
        if lane and lane_row is None:
            raise KeyError(f"unknown lane {lane!r}; create it with `joblens lane add`")
        filters = (lane_row or {}).get("filters", {})
        queries = [a.query] if a.cmd == "search" else (a.query or [])
        if a.cmd == "ingest" and not (queries or a.url or a.file):
            queries = filters.get("queries", [])
        if not (queries or getattr(a, "url", None) or getattr(a, "file", None)):
            raise ValueError("no sources: pass --query/--url/--file or give the lane a `queries` filter")
        profile_path = a.profile or filters.get("profile")
        profile = scorer.load_profile(profile_path) if profile_path else None
        fetcher, client = pipeline.make_fetcher()
        cands = pipeline.collect_candidates(queries=queries, urls=getattr(a, "url", []), files=getattr(a, "file", []),
                                            client=client, limit=a.limit)
        res = pipeline.ingest(led, cands, lane=lane, policy=_policy(a, cfg, filters), profile=profile,
                              fetcher=fetcher, receipts=log, params={"queries": queries, "lane": lane})
        _emit(res)
        return 0
    if a.cmd == "preflight":
        fetcher, _ = pipeline.make_fetcher()
        res = pipeline.preflight_target(led, a.target, policy=_policy(a, cfg), fetcher=fetcher, receipts=log)
        _emit(res)
        return {"PASS": 0, "MANUAL_REVIEW": 4}.get(res["verdict"], 5)
    if a.cmd == "score":
        _emit(pipeline.score_target(led, a.posting_id, scorer.load_profile(a.profile)))
        return 0
    if a.cmd == "applied":
        p = led.get_posting(a.target)
        if p is None:
            raise KeyError(f"no such posting: {a.target!r} (ingest it first)")
        led.record_application(p["id"], lane=a.lane, status=a.status, confirmation_id=a.confirmation, notes=a.notes)
        _emit({"posting_id": p["id"], "applications": led.applications_for(p["id"])})
        return 0
    if a.cmd == "lane":
        if a.lane_cmd == "add":
            led.upsert_lane(a.name, description=a.description, filters=json.loads(a.filters_json))
        _emit(led.list_lanes())
        return 0
    if a.cmd == "export-feed":
        data = led.export_feed(a.out, lane=a.lane)
        _emit({"out": a.out, "records": data["metrics"]["total"], "derived_export": True})
        return 0
    if a.cmd == "export-digest":
        text, items = led.export_digest(a.out, lane=a.lane, new_only=a.new_only)
        if not a.out:
            print(text, end="")
        else:
            _emit({"out": a.out, "items": len(items)})
        return 0
    if a.cmd == "status":
        _emit(led.summary(a.lane))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
