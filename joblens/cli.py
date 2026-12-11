"""JobLens command line: one surface over the whole pipeline.

  init, ingest, check, discover, scrape, search, tailor, prep-apply, preflight, score, applied, lane,
  export-feed, export-digest, status, verify-receipts, mcp

Settings precedence: flag > env (JOBLENS_DB / JOBLENS_RECEIPTS) > joblens.json > default.
"""
import argparse
import json
import os
import sys

from . import concurrency, discover, scrape, ledger as ledger_mod, pipeline, preflight, receipts, scorer, tailor


def _settings(a):
    cfg = pipeline.load_config(getattr(a, "config", None))
    db = getattr(a, "db", None) or os.environ.get("JOBLENS_DB") or cfg.get("db") or pipeline.DEFAULT_DB
    rcp = getattr(a, "receipts", None) or os.environ.get("JOBLENS_RECEIPTS") or cfg.get("receipts") or pipeline.DEFAULT_RECEIPTS
    return cfg, db, rcp


def _index_path(a, cfg):
    return getattr(a, "index", None) or os.environ.get("JOBLENS_INDEX") or cfg.get("index") or discover.DEFAULT_INDEX


def _workers(p, default=concurrency.DEFAULT_WORKERS, per_host=concurrency.DEFAULT_PER_HOST):
    p.add_argument("--workers", type=int, default=default, help=f"concurrent fetches (default {default}; 1 = sequential)")
    p.add_argument("--per-host", type=int, default=per_host, help=f"max concurrent requests per host (default {per_host})")


def _write_pair(out, md, obj):
    with open(out + ".md", "w", encoding="utf-8") as f:
        f.write(md)
    with open(out + ".json", "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)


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
    _workers(g)

    c = sub.add_parser("check", help="live-gate one or more posting URLs (no ledger)")
    c.add_argument("urls", nargs="+")
    c.add_argument("--title", help="expected job title (must appear on the page)")
    c.add_argument("--receipts", default=argparse.SUPPRESS, help=argparse.SUPPRESS)  # v2.0 position, still accepted
    _workers(c)

    d = sub.add_parser("discover", help="sync public Greenhouse/Lever/Ashby boards into the local FTS5 index")
    d.add_argument("--boards", default="builtin", help="'builtin' or a JSON / CSV board list (ats, slug[, company])")
    d.add_argument("--index", help="index path (default discover.db; env JOBLENS_INDEX)")
    d.add_argument("--content", action="store_true", help="also fetch Greenhouse descriptions (slower, richer snippets)")
    d.add_argument("--force", action="store_true", help="ignore ETag / Last-Modified / body hash and re-download")
    _workers(d, default=24, per_host=8)

    s = sub.add_parser("search", help="search the local discovery index (--web: Firecrawl web search + live gate)")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--out", help="write the result JSON (or, with --web, a live-only feed) here")
    s.add_argument("--receipts", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    s.add_argument("--web", action="store_true", help="v2.1 behaviour: Firecrawl web search, then live-gate every hit")
    s.add_argument("--ledger", action="store_true", help="with --web: run hits through the full ledger pipeline")
    s.add_argument("--index", help="discovery index path (default discover.db; env JOBLENS_INDEX)")
    s.add_argument("--ats", choices=discover.SUPPORTED_ATS)
    s.add_argument("--include-applied", action="store_true", help="keep postings the ledger says you applied to")
    s.add_argument("--apply-preflight", action="store_true",
                   help="send the hits through ingest: live gate, dedup, applied-skip, pre-flight, score, ledger")
    s.add_argument("--lane")
    s.add_argument("--profile")
    s.add_argument("--policy")
    _workers(s)

    sc2 = sub.add_parser("scrape", help="keyword + location search across public job boards (deduped, applied-skipped)")
    sc2.add_argument("query", nargs="?")
    sc2.add_argument("--query", dest="query_opt")
    sc2.add_argument("--location")
    sc2.add_argument("--remote", action="store_true", help="remote roles only")
    sc2.add_argument("--sources", default=",".join(scrape.DEFAULT_SOURCES),
                     help=f"comma list from {','.join(scrape.SOURCES)} (default: all)")
    sc2.add_argument("--limit", type=int, default=50)
    sc2.add_argument("--workers", type=int, default=8)
    sc2.add_argument("--index", help="discovery index for the ats_index source and for --ingest")
    sc2.add_argument("--cache-dir", help="cache for sources that ask to be polled sparingly")
    sc2.add_argument("--ingest", action="store_true",
                     help="also write rows to the FTS5 index and run them through the live-gated ledger pipeline")
    sc2.add_argument("--lane")
    sc2.add_argument("--profile")
    sc2.add_argument("--policy")
    sc2.add_argument("--json", action="store_true", help="full JSON output")

    t = sub.add_parser("tailor", help="Tailoring Brief (Markdown + JSON) for a verified LIVE ledger posting")
    t.add_argument("job_id")
    t.add_argument("--profile", required=True, help="profile JSON (skills/tools/years + projects/experience bullets)")
    t.add_argument("--export-prompt", action="store_true", help="include a copy-ready LLM prompt block")
    t.add_argument("--out", help="write <out>.md and <out>.json")

    pa = sub.add_parser("prep-apply", help="ATS Application-Fill Packet; refuses non-LIVE / HARD_STOP / applied; never submits")
    pa.add_argument("job_id")
    pa.add_argument("--profile", required=True)
    pa.add_argument("--force", action="store_true", help="prepare anyway (the override is recorded in the receipt)")
    pa.add_argument("--lane", default="")
    pa.add_argument("--out", help="write <out>.md and <out>.json")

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
        verdicts = concurrency.classify_many(a.urls, fetcher=fetcher, workers=a.workers, per_host=a.per_host,
                                             expected_title=a.title)
        for url, pre in zip(a.urls, verdicts):  # receipts written in input order
            verdict, rc = pipeline.verify_url(url, receipts=log, source="cli", expected_title=a.title, verdict=pre)
            print(json.dumps({"url": url, "status": verdict.status, "reason": verdict.reason,
                              "receipt_hash": rc["receipt_hash"]}))
            worst = worst or (0 if verdict.live else 2)
        return worst
    if a.cmd == "discover":
        ix = discover.Index(_index_path(a, cfg))
        try:
            res = discover.sync(ix, discover.load_boards(a.boards), workers=a.workers, per_host=a.per_host,
                                content=a.content, force=a.force)
        finally:
            ix.close()
        _emit(res)
        return 0 if res["error_count"] < res["boards"] or not res["boards"] else 6
    if a.cmd == "scrape":
        return _scrape(a, cfg, db, rcp)
    if a.cmd == "search" and not a.web:
        return _local_search(a, cfg, db, rcp)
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


def _scrape(a, cfg, db, rcp):
    q = a.query_opt or a.query
    if not q:
        print("error: pass a query (positional or --query)", file=sys.stderr)
        return 3
    ix_path = _index_path(a, cfg)
    led = ledger_mod.Ledger(db) if (os.path.exists(db) or a.ingest) else None
    try:
        res = scrape.scrape(q, location=a.location, remote=a.remote, sources=[x.strip() for x in a.sources.split(",") if x.strip()],
                            limit=a.limit, workers=a.workers, led=led, lane=a.lane, receipts=receipts.ReceiptLog(rcp),
                            index_path=ix_path, cache_dir=a.cache_dir)
        if a.ingest:
            ix = discover.Index(ix_path)
            try:
                res["indexed"] = scrape.index_rows(ix, res["rows"])
            finally:
                ix.close()
            lane_row = led.get_lane(a.lane) if a.lane else None
            filters = (lane_row or {}).get("filters", {})
            prof = a.profile or filters.get("profile")
            fetcher, _ = pipeline.make_fetcher()
            res["ingest"] = pipeline.ingest(led, scrape.to_candidates(res["rows"]), lane=a.lane,
                                            policy=_policy(a, cfg, filters), profile=scorer.load_profile(prof) if prof else None,
                                            fetcher=fetcher, receipts=receipts.ReceiptLog(rcp), workers=12,
                                            params={"scrape_query": q, "location": a.location, "lane": a.lane})
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    finally:
        if led:
            led.close()
    if a.json:
        _emit(res)
    else:
        for name, st in res["sources"].items():
            print(f"# {name:10s} {st['state']:12s} raw={st['raw_rows']:<5} matched={st['matched']:<4} {st['ms']} ms"
                  + (f"  ({st['error']})" if st["error"] else ""))
        print(f"# {json.dumps(res['counts'])}  wall={res['wall_s']}s")
        for r in res["rows"]:
            print(f"{r['source']}\t{r['employer']}\t{r['title']}\t{r['location']}\t{r['url']}")
    return 0 if res["counts"]["working_sources"] else 6


def _local_search(a, cfg, db, rcp):
    ix_path = _index_path(a, cfg)
    if not os.path.exists(ix_path):
        print(f"error: no discovery index at {ix_path}; run `joblens discover` first", file=sys.stderr)
        return 3
    ix = discover.Index(ix_path)
    led = ledger_mod.Ledger(db) if (os.path.exists(db) or a.apply_preflight) else None
    try:
        res = discover.search(ix, a.query, limit=a.limit, ats=a.ats, led=led, lane=a.lane,
                              include_handled=a.include_applied)
        if a.apply_preflight:
            lane_row = led.get_lane(a.lane) if a.lane else None
            filters = (lane_row or {}).get("filters", {})
            prof = a.profile or filters.get("profile")
            fetcher, _ = pipeline.make_fetcher()
            res["ingest"] = pipeline.ingest(led, discover.to_candidates(res["hits"]), lane=a.lane,
                                            policy=_policy(a, cfg, filters), profile=scorer.load_profile(prof) if prof else None,
                                            fetcher=fetcher, receipts=receipts.ReceiptLog(rcp), workers=a.workers,
                                            per_host=a.per_host, params={"discover_query": a.query, "lane": a.lane})
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    finally:
        ix.close()
        if led:
            led.close()
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)
    _emit(res)
    return 0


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
                              fetcher=fetcher, receipts=log, params={"queries": queries, "lane": lane},
                              workers=a.workers, per_host=a.per_host)
        _emit(res)
        return 0
    if a.cmd == "preflight":
        fetcher, _ = pipeline.make_fetcher()
        res = pipeline.preflight_target(led, a.target, policy=_policy(a, cfg), fetcher=fetcher, receipts=log)
        _emit(res)
        return {"PASS": 0, "MANUAL_REVIEW": 4}.get(res["verdict"], 5)
    if a.cmd == "tailor":
        brief = tailor.tailor(led, a.job_id, scorer.load_profile(a.profile), export_prompt=a.export_prompt)
        if a.out:
            _write_pair(a.out, tailor.brief_markdown(brief), brief)
            _emit({"out": [a.out + ".md", a.out + ".json"], "posting_id": brief["posting_id"],
                   "coverage_score": brief["coverage_score"], "keyword_gaps": [g["term"] for g in brief["keyword_gaps"][:10]]})
        else:
            print(tailor.brief_markdown(brief), end="")
        return 0
    if a.cmd == "prep-apply":
        try:
            pk = tailor.prep_apply(led, a.job_id, scorer.load_profile(a.profile), receipts=log, force=a.force, lane=a.lane)
        except tailor.PrepApplyRefused as e:
            print(json.dumps({"refused": True, "reasons": e.reasons,
                              "receipt_hash": e.receipt["receipt_hash"] if e.receipt else None,
                              "hint": "pass --force to prepare anyway (recorded)"}), file=sys.stderr)
            return 7
        if a.out:
            _write_pair(a.out, tailor.packet_markdown(pk), pk)
        _emit(pk)
        return 0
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
