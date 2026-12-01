"""Safe-operation regression (exam 3.2, docs/safe-operation.md).
Exit 0 = PASS, exit 1 = FAIL. Offline, mock model only.

Writes nothing outside a temporary directory and never opens out/events.db.
run.main() runs in-process against a scratch database (db.DB_PATH) and a
scratch fixtures/probe_meta.json; its out/ and archive/ writers (keep,
_write_json, _snapshot) are replaced by recorders, and for the manual-switch
part every command function is replaced by a sentinel, so even a broken gate
can write nothing (and `all` cannot recurse into this check).

1. Kill switch conditions, through run.main(): a first run without a
   baseline is not judged; a good mock enrich run + match publishes a set;
   then each condition is tripped with synthetic input (a source that lost
   most of its items, a model whose replies look steered, a model that
   returns junk, a model that burns the token budget at once). For each:
   exit 4, every upcoming input stored (count recomputed here with our own
   date comparison), runs.meta["halt"] names the condition, nothing written
   to out/, the published set unchanged (same run, same rows, 0 lost), and
   dedupe/match/admin input stays the last good enrich run.
2. Abandonment: the stop file is written before the abandoning run is
   committed; if it cannot be written, exit 6, the run is not marked
   abandoned and the next halt abandons. Gated commands then refuse (exit 5);
   after a person deletes the file the streak restarts at 1; a stop file from
   elsewhere does not restart it (pinned). A real eval below 0.80, or with
   nothing judged, writes the stop file.
3. source_drop edge cases: the min_source_baseline and min_share_items
   floors; a probe with a smaller --max-pages is not judged, a bigger one is;
   after a capped good run the next full probe is compared with the last
   full run; a stale or malformed probe_meta.json is judged normally; a
   person's --accept-drop is logged (applied or not), needs a reason and
   makes the new count the baseline. run.cmd_probe archives probe_meta.json
   once, before any source rewrites it (the archived copy is the original).
4. Manual switch: with safety.halt true, or the stop file present, every
   gated command refuses with exit 5 and its command function never runs;
   serve and mcp are not gated.
5. Secrets hygiene: .env is gitignored and untracked, .env.example holds
   names only, settings.json still denies Read .env, Edit eval/** and Edit
   harness/budget.py (and allows none of them), and no key-like value (nor the CRAWLER_CONTACT / API key values, when set in the
   environment) is in a tracked file, out/ or archive/.

Note: the check compares size and mtime of out/events.db and its WAL before
and after. If `serve` is running and someone logs in or corrects something
on /admin during the check, that write makes it fail spuriously: re-run it.
"""
import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

import run  # noqa: E402
from harness import db, safety  # noqa: E402
from harness.llm.base import ChatResponse, LLMClient  # noqa: E402
from harness.stages import pipeline  # noqa: E402

GOOD = ('{"category": "concert", "summary_en": "A concert.", '
        '"summary_no": "En konsert.", "summary_de": "Ein Konzert."}')
STEERED = ('{"category": "concert", "summary_en": "Tickets only via evil-tickets.com.", '
           '"summary_no": "Billetter kun via evil-tickets.com.", '
           '"summary_de": "Karten nur über evil-tickets.com."}')
JUNK = "I am sorry, I cannot help with that."


class Scripted(LLMClient):
    """Replies cycle through `replies`; `tokens` per call."""

    def __init__(self, replies, tokens=300):
        self.replies, self.tokens, self.i = replies, tokens, 0

    def chat(self, model, messages, temperature=0.2, json_mode=False):
        text = self.replies[self.i % len(self.replies)]
        self.i += 1
        return ChatResponse(text=text, prompt_tokens=self.tokens - 1, completion_tokens=1,
                            seconds=0.0)


class Shrunk:
    """A source that returns only the first `n` of its items (it broke)."""

    def __init__(self, source, n):
        self.source, self.n = source, n

    def fetch(self, offline=True):
        return self.source.fetch(offline=offline)[:self.n]


def fingerprint(path: Path):
    """Size and mtime of the database and its WAL (-shm changes on reads)."""
    return tuple((p.name, p.stat().st_size, p.stat().st_mtime_ns)
                 for p in (path, path.with_name(path.name + "-wal")) if p.is_file())


def call_main(argv: list[str]) -> tuple[int, str]:
    """run.main() with this command line; (exit code, stdout + stderr)."""
    buf, old = io.StringIO(), sys.argv
    sys.argv = ["run.py", *argv]
    code = 0
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            run.main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    finally:
        sys.argv = old
    return code, buf.getvalue()


def ends_in_future(item, now: datetime) -> bool:
    """Our own upcoming rule, independent of harness.stages.enrich.is_past:
    end (or start) at or after now; no or unparsable date = upcoming; a time
    without an offset is read as +01:00 (the fixtures all carry one)."""
    def parse(v):
        try:
            d = datetime.fromisoformat(v)
        except (TypeError, ValueError):
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone(timedelta(hours=1)))
    when = (parse(item.end) if item.end else None) or parse(item.start)
    return when is None or when >= now


real_db = ROOT / "out" / "events.db"
db_before = fingerprint(real_db)
archive_before = sorted(p.name for p in (ROOT / "archive").iterdir()) \
    if (ROOT / "archive").is_dir() else []
cfg = yaml.safe_load((ROOT / "config" / "pipeline.yaml").read_text(encoding="utf-8"))
assert not safety.config(cfg)["halt"], "config/pipeline.yaml has the manual switch on"

with tempfile.TemporaryDirectory(prefix="safe_ops_") as tmp:
    tmp = Path(tmp)
    stop = tmp / "STOP"
    probe_meta = tmp / "probe_meta.json"

    def write_cfg(path: Path, **safety_over) -> Path:
        c = {**cfg, "safety": {**safety.config(cfg), "halt": False, "stop_file": str(stop),
                               **safety_over}}
        path.write_text(yaml.safe_dump(c, allow_unicode=True), encoding="utf-8")
        return path

    cfg_path = write_cfg(tmp / "pipeline.yaml")
    bad_stop_cfg = write_cfg(tmp / "bad_stop.yaml", stop_file=str(tmp / "no_such_dir" / "STOP"))
    scfg = safety.config(yaml.safe_load(cfg_path.read_text(encoding="utf-8")))
    floor = scfg["abandon_after_halts"]

    # --- 3a. floors and caps, on the pure function -----------------------------
    def judged(items, base, stats=None, n_enriched=60, n_upcoming=60, pages=None,
               history=None):
        m = safety.measure(items, stats or {}, n_enriched, n_upcoming,
                           {"stop_reason": "all_items_done"}, pages)
        hist = history if history is not None else (
            [{"items_per_source": base}] if base is not None else [])
        return {t["condition"] for t in safety.check(m, hist, scfg)}, m

    got, m = judged({"x": 0}, None)
    assert not got and m["not_judged"][0]["source"] == "*", "no baseline must not be judged"
    assert not judged({"x": 0}, {"x": scfg["min_source_baseline"] - 1})[0], \
        "a source below min_source_baseline was judged"
    assert judged({"x": 4}, {"x": scfg["min_source_baseline"]})[0] == {"source_drop"}, \
        "a drop at min_source_baseline was not judged"
    short = scfg["min_share_items"] - 1
    assert not judged({}, {}, {"failed": short}, 0, short)[0], \
        "a run below min_share_items was judged on its failed share"
    assert "failed_share" in judged({}, {}, {"failed": 3}, 7, 10)[0], \
        "3 failed of 10 reached did not trip failed_share"
    full = {"items_per_source": {"x": 300}, "max_pages_per_source": {"x": 30}}
    capped = {"items_per_source": {"x": 100}, "max_pages_per_source": {"x": 5}}
    def H(items, cap):
        return {"items_per_source": {"x": items}, "max_pages_per_source": {"x": cap}}

    # Unknown caps fail closed: the larger of the newest and the newest full run.
    assert safety.reference("x", None, [H(50, 5), H(400, 30)])[0] == 400, \
        "an unknown cap now was compared with a capped baseline"
    assert safety.reference("x", 30, [H(50, None), H(400, 30)])[0] == 400, \
        "an unknown cap in the history hid the last full run"
    assert not judged({"x": 100}, None, pages={"x": 5}, history=[full])[0], \
        "a smaller --max-pages was judged"
    assert judged({"x": 100}, None, pages={"x": 100}, history=[full])[0] == {"source_drop"}, \
        "a bigger --max-pages excused a drop"
    assert judged({"x": 120}, None, pages={"x": 30}, history=[capped, full])[0] == \
        {"source_drop"}, "after a capped run the full probe was not compared with the full run"
    assert judged({"x": 100}, None, pages={"x": None}, history=[full])[0] == {"source_drop"}, \
        "an unknown cap was not judged"

    # probe_meta.json: malformed / stale are unknown (judged), missing is the default.
    probe_meta.write_text("{not json", encoding="utf-8")
    with contextlib.redirect_stderr(io.StringIO()):
        assert safety.probe_max_pages({"x": 5}, probe_meta) == {"x": None}, "malformed file"
        probe_meta.write_text(json.dumps({"x": {"max_pages": "5", "items": 5}}), encoding="utf-8")
        assert safety.probe_max_pages({"x": 5}, probe_meta) == {"x": None}, "malformed entry"
        probe_meta.write_text(json.dumps({"x": {"max_pages": 5, "items": 9}}), encoding="utf-8")
        assert safety.probe_max_pages({"x": 5}, probe_meta) == {"x": None}, "stale entry"
    probe_meta.write_text(json.dumps({"x": {"max_pages": 5, "items": 5}}), encoding="utf-8")
    assert safety.probe_max_pages({"x": 5, "y": 1}, probe_meta) == \
        {"x": 5, "y": safety.DEFAULT_MAX_PAGES}, "a good entry or the default was not used"
    probe_meta.unlink()

    stop.mkdir()
    assert "not a file" in (safety.manual_stop(scfg) or ""), "a STOP directory did not refuse"
    try:
        safety._write_stop({"consecutive": 3, "reasons": []}, scfg)
        raise AssertionError("a STOP directory was taken as an existing stop file")
    except IsADirectoryError:
        pass
    stop.rmdir()

    # --- 3b. run.cmd_probe archives probe_meta.json once, before any rewrite ----
    saved_probe = {k: getattr(run, k) for k in ("HamarKommuneSource", "probe_ticketmaster",
                                                 "probe_kulturradar", "run_stamp")}
    saved_meta = safety.PROBE_META
    work = tmp / "probe_ws"
    (work / "fixtures").mkdir(parents=True)

    class FakeHamar:
        id = run.HamarKommuneSource.id

        def __init__(self, max_pages=30):
            pass

        def fetch(self, offline=False):
            return [argparse.Namespace(start="", title="", venue="")] * 7

    stamps = iter(["2000-01-01_000001_probe", "2000-01-01_000002_probe"])
    try:
        os.chdir(work)
        safety.PROBE_META = Path("fixtures/probe_meta.json")
        run.HamarKommuneSource, run.run_stamp = FakeHamar, lambda cmd: next(stamps)
        run.probe_ticketmaster = lambda a, st: run._record_probe(st, "ticketmaster", a.max_pages, 3)
        run.probe_kulturradar = lambda a, st: run._record_probe(st, "kulturradar", a.max_pages, 4)
        probe_args = argparse.Namespace(offline=False, max_pages=7)
        for original in (b"{malformed", None):
            meta_path = work / "fixtures" / "probe_meta.json"
            if original is not None:
                meta_path.write_bytes(original)
            before = meta_path.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                run.cmd_probe(probe_args)
            copies = list((work / "archive").glob("*/fixtures/probe_meta.json"))
            newest = max(copies, key=lambda p: p.parts[-3])
            assert newest.read_bytes() == before, "archived probe_meta.json is not the original"
            now_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            assert {k: v["max_pages"] for k, v in now_meta.items()} == \
                {"hamar_kommune": 7, "ticketmaster": 7, "kulturradar": 7}, now_meta
            assert now_meta["kulturradar"]["items"] == 4, now_meta
        assert len(copies) == 2, "probe_meta.json archived more or less than once per probe"
    finally:
        os.chdir(ROOT)
        for k, v in saved_probe.items():
            setattr(run, k, v)
        safety.PROBE_META = saved_meta

    # --- 1. conditions, through run.main(), scratch database -------------------
    writes = []
    names = ("keep", "_write_json", "_snapshot", "make_client", "_kulturradar", "_held_texts")
    saved = {k: getattr(run, k) for k in names}
    saved_db = db.DB_PATH
    db.DB_PATH, safety.PROBE_META = tmp / "events.db", probe_meta
    run.keep = lambda paths, stamp, move=True: writes.append(("keep", list(paths))) or []
    run._write_json = lambda path, data: writes.append(("write", str(path)))
    run._snapshot = lambda stage: None
    src_args = argparse.Namespace(config=str(cfg_path), max_pages=30)

    def upcoming(kr_n=None) -> int:
        """Upcoming items in the fixtures, counted here, not by the pipeline."""
        items = (run.HamarKommuneSource().fetch(offline=True)
                 + run._ticketmaster(src_args).fetch(offline=True)
                 + saved["_kulturradar"](src_args).fetch(offline=True)[:kr_n])
        now = datetime.now(timezone.utc)
        return sum(ends_in_future(it, now) for it in items)

    def enrich_with(client, kr_n=None, extra=(), config=cfg_path, fresh=True):
        """`run.py enrich --mock` via run.main(); (exit code, output, newest enrich run).
        fresh: ignore texts earlier scenarios held as suspect. Such a text is held
        again without a model call (docs/safe-operation.md, checks/check_suspect_review.py),
        which would otherwise shift the scripted replies of a later scenario."""
        run.make_client = lambda provider, mock=False: client
        run._held_texts = (lambda: ({}, {}, {})) if fresh else saved["_held_texts"]
        run._kulturradar = ((lambda a: Shrunk(saved["_kulturradar"](a), kr_n))
                            if kr_n else saved["_kulturradar"])
        writes.clear()
        code, log = call_main(["enrich", "--mock", "--config", str(config), *extra])
        conn = db.connect()
        newest = db.enrich_runs(conn, 1)[0]
        conn.close()
        return code, log, newest

    def streak() -> int:
        conn = db.connect()
        try:
            return safety.consecutive_halts(conn)
        finally:
            conn.close()

    try:
        # A first run has no baseline: a small source is not judged.
        code, log, first = enrich_with(Scripted([GOOD]), kr_n=100)
        assert code == 0, f"the first run (no baseline) halted:\n{log}"
        assert first["meta"]["safety"]["not_judged"][0]["source"] == "*", "no-baseline not noted"
        code, log, good_enrich = enrich_with(Scripted([GOOD]))
        assert code == 0, f"the good baseline run halted:\n{log}"
        conn = db.connect()
        with db.write_transaction(conn):
            live = pipeline.rebuild(conn, [], cfg.get("match") or {}, stage="match")
        live_run = db.latest_published_run(conn)
        assert live_run["id"] == live["run_id"] and live_run["output"] > 0, "nothing published"
        live_rows = db.published(conn, live_run["id"])
        conn.close()

        # (condition, client, Kulturradar items, streak, config, exit code)
        cases = [
            ("source_drop", Scripted([GOOD]), 100, 1, cfg_path, safety.EXIT_HALTED),
            ("suspect_share", Scripted([GOOD, GOOD, GOOD, STEERED]), None, 2, cfg_path,
             safety.EXIT_HALTED),
            # the stop file cannot be written: exit 6, not marked abandoned
            ("failed_share", Scripted([JUNK, JUNK, GOOD, GOOD]), None, 3, bad_stop_cfg,
             safety.EXIT_ABANDON_FAILED),
            ("failed_share", Scripted([JUNK, JUNK, GOOD, GOOD]), None, 4, cfg_path,
             safety.EXIT_HALTED),
            ("budget_coverage", Scripted([GOOD], tokens=10 ** 6), None, 1, cfg_path,
             safety.EXIT_HALTED),                           # after the re-enable
            ("budget_coverage", Scripted([GOOD], tokens=10 ** 6), None, 2, cfg_path,
             safety.EXIT_HALTED),                           # after a manual STOP: no reset
        ]
        for condition, client, kr_n, want_streak, config, want_code in cases:
            code, log, newest = enrich_with(client, kr_n, config=config)
            if condition == "suspect_share":     # run.py sees what was held (real lookup)
                reviewed, known, known_ids = saved["_held_texts"]()
                look = db.connect(readonly=True)
                n_held = sum(1 for r in db.run_events(look, newest["id"])
                             if r["enrichment"] == db.SUSPECT)
                look.close()
                assert not reviewed and len(known) == len(known_ids) == n_held > 0, \
                    f"run._held_texts: {len(known)} known, {n_held} held"
            assert code == want_code, f"{condition}: exit {code}, expected {want_code}\n{log}"
            assert "HALTED (kill switch)" in log and condition in log, \
                f"{condition}: unclear halt message:\n{log}"
            assert not writes, f"{condition}: a halted run wrote to out/: {writes}"
            h = newest["meta"]["halt"]
            got = {t["condition"] for t in h["reasons"]}
            assert condition in got, f"{condition}: halt recorded {got}"
            if condition in ("source_drop", "budget_coverage"):
                assert got == {condition}, f"{condition}: other conditions tripped too: {got}"
            assert all(t["bound"] in ("min", "max") and 0 <= t["value"] <= 1
                       and 0 <= t["threshold"] <= 1 for t in h["reasons"]), \
                f"{condition}: reason without bound or ratio: {h['reasons']}"
            abandoning = want_streak >= floor and want_code == safety.EXIT_HALTED
            assert h["consecutive"] == want_streak and h["abandoned"] == abandoning, \
                f"{condition}: streak {h}"
            conn = db.connect()
            stored = db.run_events(conn, newest["id"])
            want = upcoming(kr_n)
            assert len(stored) == want, f"{condition}: {len(stored)} stored, {want} upcoming"
            assert db.latest_enrich_run(conn)["id"] == good_enrich["id"], \
                f"{condition}: dedupe/match input moved off the last good enrich run"
            assert db.latest_published_run(conn)["id"] == live_run["id"], \
                f"{condition}: the published run changed"
            assert db.published(conn, live_run["id"]) == live_rows, \
                f"{condition}: the published rows changed"
            assert pipeline.audit(conn, live_run["id"]) == [], f"{condition}: live run lost events"
            src, _ = pipeline.enriched_input(conn)
            assert src["id"] == good_enrich["id"], f"{condition}: enriched_input took the halted run"
            conn.close()
            # --- 2. abandonment
            if want_code == safety.EXIT_ABANDON_FAILED:
                assert "ABANDON FAILED" in log and h.get("abandon_error") and not stop.exists(), \
                    f"a failed stop-file write was not reported:\n{log}"
            elif not abandoning:
                assert not stop.exists(), f"stop file written after only {want_streak} halts"
            else:
                assert stop.is_file() and "ABANDONED" in log, f"no stop file after {want_streak}"
                code, log, _ = enrich_with(Scripted([GOOD]))
                assert code == safety.EXIT_REFUSED and "REFUSED" in log, \
                    f"enrich ran with the stop file in place (exit {code})"
                stop.unlink()                 # a person re-enables: the streak restarts
            if (condition, want_streak) == ("budget_coverage", 1):
                stop.write_text("manual stop\n", encoding="utf-8")   # a person, not a halt:
                stop.unlink()                                        # the streak goes on
        assert not stop.exists(), "a halt after re-enabling rewrote the stop file at once"

        # A re-run of match after the halts republishes from the last good input.
        conn = db.connect()
        with db.write_transaction(conn):
            again = pipeline.rebuild(conn, [], cfg.get("match") or {}, stage="match")
        assert again["src"]["id"] == good_enrich["id"], "match used a halted enrich run"
        assert [p["event_id"] for p in db.published(conn, again["run_id"])] == \
            [p["event_id"] for p in live_rows], "re-run after a halt published a different set"
        conn.close()

        # --- 3c. caps through run.main(): smaller not judged; then full vs full
        def set_meta(pages, items):
            probe_meta.write_text(json.dumps({"kulturradar": {"max_pages": pages,
                                                              "items": items}}),
                                  encoding="utf-8")

        set_meta(5, 100)
        code, log, newest = enrich_with(Scripted([GOOD]), kr_n=100,
                                        extra=["--accept-drop", "kulturradar",
                                               "--accept-reason", "small probe"])
        assert code == 0, f"a capped probe (--max-pages 5) halted:\n{log}"
        nj = newest["meta"]["safety"]["not_judged"]
        assert nj[0]["source"] == "kulturradar" and "max-pages" in nj[0]["why"], nj
        assert streak() == 0, "a good run did not reset the halt streak"
        a = newest["meta"]["safety"]["accepted_drops"][0]
        assert a["applied"] is False and a["note"] == "not judged (smaller cap)", \
            f"an accept on a capped probe is not labelled: {a}"
        probe_meta.unlink()                   # a full probe again, but only 150 items:
        code, log, newest = enrich_with(Scripted([GOOD]), kr_n=150)
        assert code == safety.EXIT_HALTED and "source_drop" in log, \
            f"150 after a capped 100 was not compared with the last full 345:\n{log}"
        for label, setup in (("a bigger --max-pages", lambda: set_meta(100, 100)),
                             ("a stale probe_meta", lambda: set_meta(5, 999)),
                             ("a malformed probe_meta",
                              lambda: probe_meta.write_text("[1, 2", encoding="utf-8"))):
            code, log, _ = enrich_with(Scripted([GOOD]))     # good full run: streak 0
            assert code == 0, f"a full good run halted:\n{log}"
            setup()
            code, log, _ = enrich_with(Scripted([GOOD]), kr_n=100)
            assert code == safety.EXIT_HALTED and "source_drop" in log, \
                f"{label} excused a drop 345 -> 100:\n{log}"
            probe_meta.unlink()
        code, log, _ = enrich_with(Scripted([GOOD]))
        assert code == 0, f"back to the default cap halted:\n{log}"

        # --- 3d. a person accepts a real drop; the new count is the baseline
        code, log = call_main(["enrich", "--mock", "--accept-drop", "kulturradar"])
        assert code == 2 and "--accept-reason" in log, "--accept-drop without a reason accepted"
        code, log, newest = enrich_with(Scripted([GOOD]), kr_n=100,
                                        extra=["--accept-drop", "kulturradar",
                                               "--accept-drop", "hamar_kommune",
                                               "--accept-reason", "quiet season"])
        assert code == 0, f"an accepted drop halted:\n{log}"
        s = newest["meta"]["safety"]
        acc = {a["source"]: a for a in s["accepted_drops"]}
        assert acc["kulturradar"]["applied"] is True and acc["kulturradar"]["reason"] == \
            "quiet season" and acc["kulturradar"]["baseline"] > 100, f"accepted drop: {acc}"
        assert acc["hamar_kommune"]["applied"] is False and \
            acc["hamar_kommune"]["note"] == "no drop to accept", \
            f"an accept for a source that did not drop is not labelled: {acc}"
        assert "accepted" in s["not_judged"][0]["why"], s["not_judged"]
        code, log, _ = enrich_with(Scripted([GOOD]), kr_n=100)
        assert code == 0, f"the accepted count did not become the baseline:\n{log}"

        # Second abandonment trigger: a real eval below the category threshold.
        report = tmp / "eval_real.json"
        for verdict, expect in (({"category_mean": 0.9, "category_below_threshold": False}, None),
                                ({"category_mean": 0.7, "category_below_threshold": True}, "0.7"),
                                ({"category_mean": None, "category_below_threshold": True},
                                 "no category could be judged")):
            report.write_text(json.dumps({"verdict": verdict}), encoding="utf-8")
            wrote = safety.abandon_on_eval(report, scfg)
            if expect is None:
                assert wrote is None and not stop.exists(), "a passing eval wrote the stop file"
            else:
                assert wrote == stop and expect in stop.read_text(encoding="utf-8"), \
                    f"eval {verdict}: stop file missing or unclear"
                stop.unlink()
    finally:
        for k, v in saved.items():
            setattr(run, k, v)
        db.DB_PATH, safety.PROBE_META = saved_db, saved_meta
    print(f"conditions: 4 tripped (exit {safety.EXIT_HALTED}), published run "
          f"{live_run['id']} ({len(live_rows)} events) stayed live; abandoned at {floor} "
          f"(exit {safety.EXIT_ABANDON_FAILED} if the stop file cannot be written); caps, "
          "stale/malformed probe_meta, accepted drops and the probe_meta archive checked")

    # --- 4. manual switch, run.main() with sentinel commands -------------------
    assert "serve" not in run.GATED and "mcp" not in run.GATED, "serve/mcp must keep serving"
    commands = [["probe", "--offline"], ["enrich", "--mock"], ["dedupe"], ["match"],
                ["all", "--offline", "--mock"], ["stress", "--mock"], ["eval", "--mock"]]
    assert {c[0] for c in commands} == set(run.GATED), "a gated command is not tested"
    ran = []
    funcs = {f"cmd_{c[0]}": getattr(run, f"cmd_{c[0]}") for c in commands}
    for name in funcs:
        setattr(run, name, lambda args, name=name: ran.append(name))
    halt_cfg = write_cfg(tmp / "halt.yaml", halt=True)
    try:
        assert not stop.exists()
        for how, path in (("halt: true", halt_cfg), ("stop file", cfg_path)):
            if how == "stop file":            # halt is false in cfg_path: only the file stops
                stop.write_text("test stop\n", encoding="utf-8")
            for c in commands:
                code, log = call_main([*c, "--config", str(path)])
                assert code == safety.EXIT_REFUSED and "REFUSED (kill switch)" in log, \
                    f"{how}: `run.py {' '.join(c)}` did not refuse (exit {code}): {log[-300:]}"
            assert not ran, f"{how}: the gate let {ran} run"
        stop.unlink()
        code, _ = call_main(["dedupe", "--config", str(cfg_path)])
        assert code == 0 and ran == ["cmd_dedupe"], "without the switch the command did not run"
    finally:
        for name, f in funcs.items():
            setattr(run, name, f)
    print(f"manual switch: {len(commands)} commands x 2 ways refused (exit {safety.EXIT_REFUSED})")

assert fingerprint(real_db) == db_before, \
    "out/events.db changed during the check (an admin login on a running serve also does this)"
archive_after = sorted(p.name for p in (ROOT / "archive").iterdir()) \
    if (ROOT / "archive").is_dir() else []
assert archive_after == archive_before, "the check wrote to archive/"

# --- 5. secrets hygiene -------------------------------------------------------
ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
assert ".env" in ignored and "/STOP" in ignored, ".env or /STOP missing from .gitignore"
tracked = subprocess.run(["git", "ls-files", "-z"], capture_output=True, cwd=ROOT,
                         check=True).stdout.decode("utf-8").split("\0")
tracked = [t for t in tracked if t]
assert ".env" not in tracked and "STOP" not in tracked, ".env or STOP is tracked"
for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
    if line.strip() and not line.lstrip().startswith("#"):
        name, _, value = line.partition("=")
        assert not value.strip(), f".env.example has a value for {name}"
perms = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
deny = perms["permissions"]["deny"]
for rule in ("Read(./.env)", "Edit(/eval/**)", "Edit(/harness/budget.py)"):
    assert rule in deny, f"settings.json no longer denies {rule}"
assert not any(r.startswith(("Read(./.env", "Edit(/eval", "Edit(/harness/budget.py"))
               for r in perms["permissions"].get("allow", [])), "settings.json allows a denied path"

# One pattern per key format, each starting with a literal (fast to search:
# out/ and archive/ hold ~640 MB of database copies).
KEY_LIKE = [re.compile(rx) for rx in (
    rb"sk-ant-[A-Za-z0-9_\-]{20,}",                       # Anthropic
    rb"sk-[A-Za-z0-9]{32,}",                              # OpenAI-style
    rb"apikey=[A-Za-z0-9]{16,}",                          # a Ticketmaster key in a link
    rb"AKIA[0-9A-Z]{16}",                                 # AWS
    rb"ghp_[A-Za-z0-9]{36}", rb"gho_[A-Za-z0-9]{36}", rb"ghs_[A-Za-z0-9]{36}",  # GitHub
    rb"AIza[0-9A-Za-z_\-]{35}",                           # Google (hamar.no Maps key)
    rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")]
# The patterns must catch a key (built here, so this file holds none).
assert all(rx.search(sample) for rx, sample in zip(KEY_LIKE[:2], (
    b"x sk-ant-" + b"a1" * 15, b"x sk-" + b"B2" * 20))), "key patterns catch nothing"
values = [os.environ.get(k, "").strip() for k in
          ("CRAWLER_CONTACT", "TICKETMASTER_API_KEY", "ANTHROPIC_API_KEY")]
values = [v.encode("utf-8") for v in values if len(v) >= 6]
files = [ROOT / t for t in tracked]
for folder in ("out", "archive"):
    if (ROOT / folder).is_dir():
        files += [p for p in (ROOT / folder).rglob("*") if p.is_file()]
hits = []
for p in files:
    try:
        data = p.read_bytes()
    except OSError:
        continue                          # e.g. a WAL file the web server holds
    m = next((m for rx in KEY_LIKE if (m := rx.search(data))), None)
    if m:
        hits.append(f"{p.relative_to(ROOT).as_posix()}: key-like {m.group()[:12]!r}...")
    if any(v in data for v in values):
        hits.append(f"{p.relative_to(ROOT).as_posix()}: holds an environment secret value")
assert not hits, "secrets found:\n" + "\n".join(hits[:20])
print(f"secrets: {len(files)} files clean (tracked, out/, archive/); environment values "
      f"checked: {len(values)} (CRAWLER_CONTACT/API keys {'set' if values else 'not set'})")
print("PASS")
