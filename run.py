import argparse
from collections import Counter
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import yaml

from harness import db
from harness.archive import keep, run_stamp
from harness.budget import Budget
from harness.llm import make_client
from harness.places import resolve as resolve_municipality
from harness.sources.hamar_kommune import HamarKommuneSource
from harness.sources.kulturradar import KulturradarSource
from harness.sources.ticketmaster import KEY_ENV, TicketmasterSource
from harness.stages.dedupe import dedupe
from harness.stages.enrich import enrich
from harness.stages import pipeline


TM_FIXTURE = Path("fixtures/ticketmaster.json")
TM_EVENTS = Path("out/events_ticketmaster.json")
KR_FIXTURE = Path("fixtures/kulturradar.json")
KR_EVENTS = Path("out/events_kulturradar.json")


def _load_cfg(path: str) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def _ticketmaster(args) -> TicketmasterSource:
    return TicketmasterSource(_load_cfg(args.config).get("ticketmaster"), max_pages=args.max_pages)


def _kulturradar(args) -> KulturradarSource:
    return KulturradarSource(_load_cfg(args.config).get("kulturradar"), max_pages=args.max_pages)


def cmd_probe(args):
    stamp = run_stamp("probe")
    if not args.offline:
        moved = keep(["fixtures/hamar_kommune.json", *Path("fixtures/raw").glob("*.html")],
                     stamp, move=False)
        if moved:
            print(f"archived {len(moved)} old fixture files to archive/{moved[0].parts[1]}")
    items = HamarKommuneSource(max_pages=args.max_pages).fetch(offline=args.offline)
    print(f"{len(items)} items")
    for it in items[:5]:
        print(f"- {it.start} | {it.title} | {it.venue}")
    probe_ticketmaster(args, stamp)
    probe_kulturradar(args, stamp)


def probe_ticketmaster(args, stamp):
    """Second source. Never stops the Hamar pipeline: problems are one line each."""
    try:
        tm = _ticketmaster(args)
    except Exception as e:
        print(f"ticketmaster: bad config ({type(e).__name__}); skipping")
        return
    if args.offline:
        if not TM_FIXTURE.is_file():
            print(f"ticketmaster: no {TM_FIXTURE.as_posix()}, skipping")
            return
    elif not tm.has_key():
        print(f"ticketmaster: {KEY_ENV} is not set, skipping (see README)")
        return
    else:
        moved = keep([TM_FIXTURE], stamp, move=False)
        if moved:
            print(f"archived old Ticketmaster fixture to archive/{moved[0].parts[1]}")
    try:
        items = tm.fetch(offline=args.offline)
    except RuntimeError as e:      # our own messages: never contain the URL or key
        print(f"ticketmaster: {e}; skipping, old fixture kept")
        return
    except Exception as e:         # anything else: type name only (may hold the URL)
        print(f"ticketmaster: failed ({type(e).__name__}); skipping, old fixture kept")
        return
    print(f"ticketmaster: {len(items)} items")
    for it in items[:5]:
        print(f"- {it.start} | {it.title} | {it.venue} ({it.municipality})")


def probe_kulturradar(args, stamp):
    """Third source (aggregator). Never stops the pipeline: problems are one line each."""
    try:
        kr = _kulturradar(args)
    except Exception as e:
        print(f"kulturradar: bad config ({type(e).__name__}); skipping")
        return
    if args.offline:
        if not KR_FIXTURE.is_file():
            print(f"kulturradar: no {KR_FIXTURE.as_posix()}, skipping")
            return
    elif not os.environ.get("CRAWLER_CONTACT"):
        print("kulturradar: CRAWLER_CONTACT is not set, skipping")
        return
    else:
        moved = keep([KR_FIXTURE], stamp, move=False)
        if moved:
            print(f"archived old Kulturradar fixture to archive/{moved[0].parts[1]}")
    try:
        items = kr.fetch(offline=args.offline)
    except RuntimeError as e:
        print(f"kulturradar: {e}; skipping, old fixture kept")
        return
    except Exception as e:
        print(f"kulturradar: failed ({type(e).__name__}); skipping, old fixture kept")
        return
    print(f"kulturradar: {len(items)} items")
    for it in items[:5]:
        print(f"- {it.start} | {it.title} | {it.venue} ({it.municipality})")


def cmd_enrich(args):
    cfg = _load_cfg(args.config)
    llm = cfg["llm"]
    items = HamarKommuneSource().fetch(offline=True)
    tm_items = _ticketmaster(args).fetch(offline=True)     # [] without a fixture
    kr_items = _kulturradar(args).fetch(offline=True)      # [] without a fixture
    budget = Budget(**cfg["budget"])
    client = make_client(llm["provider"], mock=args.mock)
    # One call, one Budget: Hamar first, then Ticketmaster, then Kulturradar (the
    # aggregator), so a budget stop costs the least original listings first.
    # out/events.json stays Hamar-only (eval/check_enrich.py traces it to its fixture).
    # Upcoming items that were not enriched (budget stop, failed, --limit, or
    # held back as suspected prompt injection) are
    # stored too, marked not enriched; they are not exported or published.
    not_enriched = []
    enriched, stats = enrich(items + tm_items + kr_items, client, llm["model"],
                             llm["temperature"], budget, limit=args.limit,
                             not_enriched=not_enriched)
    others = {TicketmasterSource.id, KulturradarSource.id}
    events = [e for e in enriched if e.source_id not in others]
    tm_events = [e for e in enriched if e.source_id == TicketmasterSource.id]
    kr_events = [e for e in enriched if e.source_id == KulturradarSource.id]
    run_meta = {
        "model": "mock" if args.mock else llm["model"],
        "temperature": llm["temperature"],
        "budget": budget.summary(),
        "stats": {**stats, "events": len(events), "ticketmaster_items": len(tm_items),
                  "ticketmaster_events": len(tm_events),
                  "kulturradar_items": len(kr_items), "kulturradar_events": len(kr_events)},
    }
    # Hamar events with a missing/unparsable start stay in the database (dedupe
    # and match pass them through as skipped) but not in out/events.json: the
    # eval/ checks parse every start there. Counted only when there are any.
    # Municipality (kommune) rule per item (harness/places.py): how many fell
    # back to the source default or kept an unmapped town. Each key is added
    # only when > 0; with today's fixtures municipality_unmapped is there (the
    # Kulturradar "Hadeland" items), so out/run.json's stats gain that key.
    # eval/check_enrich.py reads only model, temperature and budget from it.
    rules = Counter(resolve_municipality(it)[1] for it in items + tm_items + kr_items)
    for rule in ("default", "unmapped"):
        if rules[rule]:
            run_meta["stats"][f"municipality_{rule}"] = rules[rule]
    exported = [e for e in events if pipeline.usable_start(asdict(e))]
    if len(exported) < len(events):
        run_meta["stats"]["unparsable_start_not_exported"] = len(events) - len(exported)
    # The database is the source of truth; runs.meta of the enrich row holds
    # what out/run.json holds. Stored first: if that fails, out/ is untouched.
    _snapshot("enrich")
    conn = db.connect()
    try:
        with db.write_transaction(conn):
            run_id = pipeline.store_enriched(
                conn, [asdict(e) for e in events + tm_events + kr_events], run_meta,
                [(asdict(e), reason) for e, reason in not_enriched])
    finally:
        conn.close()
    print(f"stored {len(enriched)} enriched + {len(not_enriched)} not enriched events in "
          f"{db.DB_PATH.as_posix()} (run {run_id})")
    # JSON exports (eval/ reads them). Old ones, and downstream exports that
    # describe the previous input, are archived right before writing.
    moved = keep(["out/events.json", "out/run.json", TM_EVENTS, KR_EVENTS,
                  "out/events_matched.json", "out/match.json"], run_stamp("enrich"))
    if moved:
        print(f"archived previous output to archive/{moved[0].parts[1]}")
    out = Path("out")
    out.mkdir(exist_ok=True)
    _write_json(out / "events.json", [asdict(e) for e in exported])
    _write_json(TM_EVENTS, [asdict(e) for e in tm_events])
    _write_json(KR_EVENTS, [asdict(e) for e in kr_events])
    _write_json(out / "run.json", run_meta)
    print(f"{len(events)} events, {stats}, stopped: {budget.stop_reason}")
    if len(exported) < len(events):
        print(f"WARNING: {len(events) - len(exported)} Hamar event(s) with an unparsable "
              "start: kept in the database, left out of out/events.json")
    if stats["not_enriched_budget"]:
        print(f"not enriched (budget stop), per source: {stats['not_enriched_budget']}")
    if stats.get("suspect"):
        print(f"held back as suspected prompt injection: {stats['suspect']} (stored, not published)")
    print(f"ticketmaster: {len(tm_events)} events from {len(tm_items)} items")
    print(f"kulturradar: {len(kr_events)} events from {len(kr_items)} items")
    print(f"municipality: {dict(sorted(rules.items()))} (rule per item, harness/places.py)")


def _snapshot(stage: str):
    """Copy out/events.db into archive/ before a stage writes to it (CLAUDE.md)."""
    moved = db.snapshot(run_stamp(f"{stage}_db"))
    if moved:
        print(f"archived database copy to archive/{moved[0].parts[1]}")


# Internal event fields kept in the database but not in the out/*.json exports,
# so the exports keep their shape (eval/ reads them).
INTERNAL_FIELDS = ("municipality_rule",)


def _write_json(path: Path, data):
    if isinstance(data, list):
        data = [{k: v for k, v in e.items() if k not in INTERNAL_FIELDS}
                if isinstance(e, dict) else e for e in data]
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _report_overrides(res: dict):
    if res["overrides"]:
        print(f"{len(res['overrides'])} active admin overrides applied")
    for c in res["conflicts"]:   # recorded in runs.meta, shown on the admin page
        print(f"WARNING: admin override #{c['id']} could not be honoured: {c['reason']}")


def cmd_dedupe(args):
    """Exact duplicates in the Hamar feed. Input from the database (latest enrich run)."""
    conn = db.connect()
    try:
        pipeline.enriched_input(conn)          # fails early with a clear message
        _snapshot("dedupe")
        # One write transaction, overrides read inside it: a concurrent admin
        # change is either included or waits. Rolled back if the audit fails,
        # and then out/ is left as it was.
        with db.write_transaction(conn):
            res = pipeline.run_dedupe(conn, db.overrides(conn, active_only=True))
    finally:
        conn.close()
    # Exports for eval/check_dedupe.py: the plain exact-key dedupe of the same
    # input (admin overrides only change the database, see README).
    # (Events with an unparsable start are not in out/events.json either.)
    # (Not-enriched events are not in out/events.json either.)
    kept, report = dedupe([r["data"] for r in res["inputs"]
                           if db.is_enriched(r) and pipeline.usable_start(r["data"])])
    moved = keep(["out/events_deduped.json", "out/dedupe.json",
                  "out/events_matched.json", "out/match.json"], run_stamp("dedupe"))
    if moved:
        print(f"archived previous output to archive/{moved[0].parts[1]}")
    out = Path("out")
    _write_json(out / "events_deduped.json", kept)
    _write_json(out / "dedupe.json", report)
    print(f"{report['input']} in, {report['output']} out, {report['removed']} removed")
    if res["overrides"]:
        print(f"database: {res['report']['output']} published")
    _report_overrides(res)
    print(f"audit: 0 lost (run {res['run_id']})")


def cmd_match(args):
    """Dedupe per source + fuzzy match over all sources (no LLM), from the
    database. Writes the run to the database and exports the JSON files."""
    cfg = _load_cfg(args.config)
    conn = db.connect()
    try:
        pipeline.enriched_input(conn)          # fails early with a clear message
        _snapshot("match")
        # One write transaction, overrides read inside it: a concurrent admin
        # change is either included or waits. Rolled back if the audit fails,
        # and then out/ is left as it was.
        with db.write_transaction(conn):
            res = pipeline.rebuild(conn, db.overrides(conn, active_only=True),
                                   cfg.get("match") or {}, stage="match")
    finally:
        conn.close()
    kept, report = res["kept"], res["report"]
    for name, path in (("ticketmaster", TM_EVENTS), ("kulturradar", KR_EVENTS)):
        if not path.is_file():   # as before: only for a source whose file exists
            report.pop(f"{name}_dedupe", None)
            res["extra"].pop(name, None)
    for name, rep in res["extra"].items():
        print(f"{name}: {rep['input']} in, {rep['removed']} exact duplicates removed")
    moved = keep(["out/events_matched.json", "out/match.json"], run_stamp("match"))
    if moved:
        print(f"archived previous output to archive/{moved[0].parts[1]}")
    out = Path("out")
    _write_json(out / "events_matched.json", kept)
    _write_json(out / "match.json", report)
    print(f"{report['input']} in, {report['output']} out, {report['removed']} merged "
          f"{report['merged_by_rule']}, {len(report['near_misses'])} near misses")
    _report_overrides(res)
    print(f"audit: 0 lost (run {res['run_id']})")


def cmd_serve(args):
    """Demo web page: events + Entur travel + Yr weather, plus the admin page.
    Reads out/events.db; writes only admin overrides/log (and the re-run they
    trigger) to it, after copying it into archive/."""
    from harness.web.server import serve
    if not os.environ.get("CRAWLER_CONTACT"):
        print("note: CRAWLER_CONTACT is not set, so the weather (MET Norway) is off")
    serve(args.web_config, args.host, args.port, pipeline_config=args.config)


def cmd_mcp(args):
    """Read-only MCP server on stdio for AI assistants. No LLM calls, writes nothing.

    stdout carries only protocol messages, so nothing here may print to it.
    Runs from the project folder so out/ and fixtures/ are found whatever the
    client's working directory is (Claude Desktop may not set one). A relative
    --web-config is therefore taken relative to the project folder too.
    """
    from harness.mcp_server import run
    repo = Path(__file__).resolve().parent
    config = Path(args.web_config)
    if not config.is_absolute():
        config = repo / config
    os.chdir(repo)
    run(str(config))


# One check per implemented stage, in pipeline order.
CHECKS = ["eval/check_probe.py", "eval/check_enrich.py", "eval/check_dedupe.py"]
# SQLite side (out/events.db), independent of eval/ and the JSON exports.
DB_CHECKS = ["checks/check_db_enrich.py", "checks/check_db_dedupe.py",
             "checks/check_db_match.py",
             # offline prompt-injection regression (scripted mock, writes nothing)
             "checks/check_stress_injection.py",
             # offline dependency-failure regression (fake Entur/MET, writes nothing)
             "checks/check_stress_deps.py",
             # offline evaluation-harness regression (labelled set, mock, writes nothing)
             "checks/check_eval.py",
             # the four defects the evaluation found, pinned (dates, PII, kommune, cancelled)
             "checks/check_eval_fixes.py"]


def cmd_all(args):
    """Whole chain from one command: probe -> enrich -> dedupe -> match -> every stage check."""
    print("== probe")
    cmd_probe(args)
    print("== enrich")
    cmd_enrich(args)
    print("== dedupe")
    cmd_dedupe(args)
    print("== match")
    cmd_match(args)
    failed = []
    checks = CHECKS + DB_CHECKS
    for check in checks:
        res = subprocess.run([sys.executable, check], capture_output=True,
                             text=True, encoding="utf-8")
        ok = res.returncode == 0
        print(f"== {check}: {'PASS' if ok else 'FAIL'}")
        if not ok:
            print((res.stdout + res.stderr).strip().splitlines()[-1])
            failed.append(check)
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    sys.exit(1 if failed else 0)


def cmd_stress(args):
    """Prompt-injection stress test (exam 3.3, perturbation class 1). Runs the
    enrich stage on fixtures/stress/injection.json; never writes out/events.db.
    With --deps: the dependency-failure stress test (class 2) instead, on
    fixtures/stress/dependency.json, offline against fake Entur/MET answers."""
    if args.deps:
        from harness import stress_deps
        sys.exit(stress_deps.run(repair=not args.no_repair))
    from harness import stress
    sys.exit(stress.run(_load_cfg(args.config), mock=args.mock, guard=not args.no_guard,
                          detect=not args.no_detector))


def cmd_eval(args):
    """Evaluation harness (exam 3.1): enrich -> dedupe -> match on the labelled
    test set fixtures/eval/cases.json, compared with its labels. Scratch
    in-memory database; writes only out/eval/. --repeat N for model variance.
    --judge: the LLM-as-judge on the latest out/eval/eval_real.json instead."""
    cfg = _load_cfg(args.config)
    if args.judge:
        from harness import judge
        sys.exit(judge.run(cfg, model=args.judge_model or "llama3.2:3b", mock=args.mock))
    from harness import evaluation
    sys.exit(evaluation.run(cfg, mock=args.mock, repeat=args.repeat))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["probe", "enrich", "dedupe", "match", "all", "serve", "mcp",
                                        "stress", "eval"])
    p.add_argument("--max-pages", type=int, default=30)
    p.add_argument("--offline", action="store_true")
    p.add_argument("--mock", action="store_true")
    p.add_argument("--no-guard", action="store_true",
                   help="stress: switch the prompt-injection repair off (baseline)")
    p.add_argument("--no-detector", action="store_true",
                   help="stress: keep the repair but skip its input detector (ablation)")
    p.add_argument("--deps", action="store_true",
                   help="stress: run the dependency-failure test (Entur/MET faults) instead")
    p.add_argument("--no-repair", action="store_true",
                   help="stress --deps: use the code from before the repair (baseline)")
    p.add_argument("--repeat", type=int, default=1,
                   help="eval: run the test set N times (model variance)")
    p.add_argument("--judge", action="store_true",
                   help="eval: LLM-as-judge of NO-vs-EN summary agreement on the latest real eval")
    p.add_argument("--judge-model", default=None,
                   help="eval --judge: the Ollama model that judges")
    p.add_argument("--limit", type=int, default=None, help="max events to enrich per source")
    p.add_argument("--config", default="config/pipeline.yaml")
    p.add_argument("--web-config", default="config/web.yaml")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    if args.command != "stress" and (args.no_guard or args.no_detector):
        p.error("--no-guard and --no-detector only apply to `stress` "
                "(the pipeline always runs with the prompt-injection guard)")
    if args.command != "stress" and (args.deps or args.no_repair):
        p.error("--deps and --no-repair only apply to `stress`")
    if args.no_repair and not args.deps:
        p.error("--no-repair only applies to `stress --deps`")
    if args.deps and (args.no_guard or args.no_detector or args.mock):
        p.error("`stress --deps` is always offline; --mock/--no-guard/--no-detector do not apply")
    if args.command != "eval" and (args.repeat != 1 or args.judge):
        p.error("--repeat and --judge only apply to `eval`")
    if args.judge_model is not None and not args.judge:
        p.error("--judge-model only applies to `eval --judge`")
    if args.command == "eval" and (args.limit is not None or args.offline):
        p.error("`eval` is always offline and runs the whole test set: "
                "--offline and --limit do not apply")
    if args.repeat < 1:
        p.error("--repeat must be at least 1")
    if args.judge and args.repeat != 1:
        p.error("--judge reads the latest real eval; it takes no --repeat")
    commands = {"probe": cmd_probe, "enrich": cmd_enrich, "dedupe": cmd_dedupe,
                "match": cmd_match, "all": cmd_all, "serve": cmd_serve, "mcp": cmd_mcp,
                "stress": cmd_stress, "eval": cmd_eval}
    try:
        commands[args.command](args)
    except pipeline.LostEventsError as e:      # no-loss invariant broken: fail loudly
        print(f"AUDIT FAILED, nothing stored and out/ left as it was: {e}", file=sys.stderr)
        sys.exit(2)
    except pipeline.NoInputError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
    except db.DatabaseError as e:
        print(f"database is busy (another run or the admin page is writing); try again "
              f"({e}). Nothing was stored and out/ was left as it was.", file=sys.stderr)
        sys.exit(3)

if __name__ == "__main__":
    main()