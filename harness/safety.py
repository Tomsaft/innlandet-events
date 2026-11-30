"""Pipeline kill switch (exam 3.2, docs/safe-operation.md).

Two parts:

1. Manual switch / abandonment: `safety.halt: true` in config/pipeline.yaml,
   or the stop file (`safety.stop_file`, default STOP in the project folder,
   gitignored) existing. run.py then refuses every command that crawls, calls
   a model or publishes (probe, enrich, dedupe, match, all, stress, eval) with
   exit code 5. `serve` and `mcp` keep serving the last published set
   read-only; admin corrections are a person at the keyboard, not autonomous
   operation, so they stay allowed. After `abandon_after_halts` halted enrich
   runs in a row the pipeline writes the stop file itself: autonomous
   operation is abandoned until a person has looked and deletes the file.
   The streak restarts after a re-enable: a halted run after an abandoning
   one can only exist because a person removed the stop file in between.

2. Automatic halt conditions, evaluated by `run.py enrich` on every run
   before anything can be published (gate()). If one trips, the run's inputs
   are still stored (no event is lost: they are in the enrich run, marked in
   runs.meta["halt"]), but the run is quarantined: db.latest_enrich_run()
   skips it, so dedupe/match/admin re-runs keep working on the last good
   enrich run, db.latest_published_run() keeps serving the last good
   published set, out/*.json is left as it was, and run.py exits with 4.

Pure code, no model call, no network. The only file it writes is the stop file.
"""
import json
import sys
from pathlib import Path

from harness import db

DEFAULTS = {
    "halt": False,
    "stop_file": "STOP",
    # A source returning < 50 % of the items of the last good run broke or
    # changed its markup. Only judged when the last good run had >= 10 items
    # (a tiny source can halve by chance) and both probes used the same
    # --max-pages (a deliberately smaller probe is not a breakage).
    "min_source_ratio": 0.5,
    "min_source_baseline": 10,
    # Share of the items the run reached (enriched + failed + suspect, minus
    # texts an admin already decided on: measure()).
    # Only judged from 10 reached items up (below that one item is > 10 %).
    "max_suspect_share": 0.10,
    "max_failed_share": 0.25,
    "min_share_items": 10,
    # A Budget stop (max_turns/max_tokens/max_seconds) must still have enriched
    # >= 50 % of what the run was sized for: min(upcoming items, max_turns).
    "min_budget_coverage": 0.5,
    # Halted enrich runs in a row before the stop file is written.
    "abandon_after_halts": 3,
}
BUDGET_STOPS = ("max_turns", "max_tokens", "max_seconds")
EXIT_HALTED, EXIT_REFUSED, EXIT_ABANDON_FAILED = 4, 5, 6
# run.py's --max-pages default. Fixtures probed before fixtures/probe_meta.json
# existed count as probed with it (every archived Hamar fixture has exactly 30).
DEFAULT_MAX_PAGES = 30
PROBE_META = Path("fixtures/probe_meta.json")


class Halted(RuntimeError):
    """A halt condition tripped: inputs stored, published set not replaced."""


class AbandonFailed(Halted):
    """Halted at the abandonment limit, but the stop file could not be written."""


def config(cfg: dict) -> dict:
    """The `safety:` section of config/pipeline.yaml over DEFAULTS."""
    return {**DEFAULTS, **((cfg or {}).get("safety") or {})}


def _stop_path(scfg: dict) -> Path:
    return Path(scfg.get("stop_file") or DEFAULTS["stop_file"])


def manual_stop(scfg: dict) -> str | None:
    """Why autonomous operation is switched off, or None."""
    if scfg.get("halt"):
        return "safety.halt is true in the pipeline config"
    stop = _stop_path(scfg)
    if stop.is_file():
        first = stop.read_text(encoding="utf-8").strip().splitlines()[:1]
        return f"stop file {stop.as_posix()} exists" + (f" ({first[0]})" if first else "")
    if stop.exists():                   # a directory or similar: refuse too (fail closed)
        return f"stop path {stop.as_posix()} exists but is not a file (fix or remove it)"
    return None


def load_probe_meta(path: Path | None = None) -> dict:
    """fixtures/probe_meta.json as {source_id: {max_pages, items, probe} or
    None}. Missing file: {}. A malformed file gives {"*": None}, a malformed
    entry gives None for that source; both with a warning on stderr, and
    those sources are judged normally (fail closed, see probe_max_pages)."""
    path = Path(path or PROBE_META)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        print(f"warn: {path.as_posix()} unreadable ({type(e).__name__}); "
              "source drops are judged normally", file=sys.stderr)
        return {"*": None}
    if not isinstance(data, dict):
        print(f"warn: {path.as_posix()} is not an object; source drops are judged normally",
              file=sys.stderr)
        return {"*": None}
    out = {}
    for source, v in data.items():
        ok = (isinstance(v, dict) and type(v.get("max_pages")) is int and v["max_pages"] > 0
              and type(v.get("items")) is int and v["items"] >= 0)
        if not ok:
            print(f"warn: {path.as_posix()}: bad entry for {source!r}; judged normally",
                  file=sys.stderr)
        out[source] = v if ok else None
    return out


def probe_max_pages(items_per_source: dict, path: Path | None = None) -> dict:
    """source_id -> the --max-pages of the live probe that wrote its fixture,
    or None = unknown (always judged). No file or no entry: DEFAULT_MAX_PAGES
    (every fixture from before the file has exactly 30 Hamar items). A
    malformed entry, or one whose `items` differs from the fixture's actual
    count (stale: the fixture was replaced without it), is unknown."""
    meta = load_probe_meta(path)
    out = {}
    for source, n in items_per_source.items():
        if "*" in meta or (source in meta and meta[source] is None):
            out[source] = None
        elif source not in meta:
            out[source] = DEFAULT_MAX_PAGES
        elif meta[source]["items"] != n:
            print(f"warn: probe_meta says {meta[source]['items']} {source} items, the fixture "
                  f"has {n}: stale, so the source drop is judged normally", file=sys.stderr)
            out[source] = None
        else:
            out[source] = meta[source]["max_pages"]
    return out


def measure(items_per_source: dict, stats: dict, n_enriched: int, n_upcoming: int,
            budget: dict, max_pages: dict | None = None) -> dict:
    """The measured values the conditions are judged on (stored every run).
    max_pages: source -> int or None (unknown); a source not in it: default."""
    # A text an admin already decided on (stats suspect_reviewed, held without
    # a model call) is neither a new suspect nor a reached item: it is left out
    # of both sides of the shares, so reviewed copies cannot dilute a new
    # attack. A text held before but not yet decided (suspect_known) still counts.
    reviewed = stats.get("suspect_reviewed", 0)
    attempted = n_enriched + stats.get("failed", 0) + stats.get("suspect", 0) - reviewed
    planned = min(n_upcoming, (budget.get("limits") or {}).get("max_turns") or n_upcoming)
    return {
        "items_per_source": dict(items_per_source),
        "max_pages_per_source": {s: (max_pages or {}).get(s, DEFAULT_MAX_PAGES)
                                 for s in items_per_source},
        "attempted": attempted,
        "suspect_share": round((stats.get("suspect", 0) - reviewed) / attempted, 3)
                         if attempted else 0.0,
        "failed_share": round(stats.get("failed", 0) / attempted, 3) if attempted else 0.0,
        "budget_stop": budget.get("stop_reason"),
        "budget_coverage": round(n_enriched / planned, 3) if planned else 1.0,
    }


def reference(source: str, pages_now, history: list[dict]) -> tuple | None:
    """(items, max_pages, capped) of the good run this source is compared
    with, or None (no good run has the source). history: meta["safety"] of
    the good enrich runs, newest first.

    - This probe used a smaller cap than the newest good run: capped=True,
      not judged (a deliberately smaller probe explains fewer items).
    - Otherwise: the newest good run whose cap was at least this probe's, so
      a capped baseline is passed over for an older full one; if there is
      none (the cap went up), the newest. A bigger cap can never explain
      fewer items, so that is judged.
    - An unknown cap (None), on this probe or on the newest good run, is
      judged (fail closed): against the larger item count of the newest good
      run and the newest good run whose known cap is at least this probe's
      (or DEFAULT_MAX_PAGES when this probe's is unknown)."""
    runs = [(h["items_per_source"][source],
             (h.get("max_pages_per_source") or {}).get(source, DEFAULT_MAX_PAGES))
            for h in history if source in (h.get("items_per_source") or {})]
    if not runs:
        return None
    newest = runs[0]
    if pages_now is None or newest[1] is None:
        floor = DEFAULT_MAX_PAGES if pages_now is None else pages_now
        full = next((r for r in runs if r[1] is not None and r[1] >= floor), newest)
        return (*max(newest, full, key=lambda r: r[0]), False)
    if pages_now < newest[1]:
        return (*newest, True)
    ref = next((r for r in runs if r[1] is not None and r[1] >= pages_now), newest)
    return (*ref, False)


def check(m: dict, history: list[dict] | None, scfg: dict,
          accept: dict | None = None) -> list[dict]:
    """Tripped conditions: [{condition, bound, source, value, threshold, why}].
    bound "min": trips when value < threshold; "max": when value > threshold;
    every value and threshold is a ratio 0..1. `history`: meta["safety"] of
    the good enrich runs, newest first (empty: source_drop not judged).
    `accept`: source -> reason, a person's --accept-drop. Sources not judged
    are listed in m["not_judged"] ([{source, why}]); every --accept-drop is
    logged in m["accepted_drops"] with applied true (a drop was accepted) or
    false (that source did not drop, so nothing was accepted)."""
    trips, skipped, accepted = [], [], []
    accept = dict(accept or {})
    history = [h for h in history or [] if h and h.get("items_per_source") is not None]
    if not history:
        skipped.append({"source": "*", "why": "no baseline: no earlier good run with measures"})
    for source in sorted({s for h in history for s in h["items_per_source"]}):
        now = m["items_per_source"].get(source, 0)
        before, pages_then, capped = reference(
            source, m["max_pages_per_source"].get(source, DEFAULT_MAX_PAGES), history)
        if before < scfg["min_source_baseline"] or now >= scfg["min_source_ratio"] * before:
            continue
        if capped:
            skipped.append({"source": source, "why": "probed with --max-pages "
                            f"{m['max_pages_per_source'].get(source)}, smaller than the last "
                            f"good run's {pages_then}"})
            if source in accept:                 # dropped, but not judged at all
                accepted.append({"source": source, "reason": accept.pop(source),
                                 "applied": False, "items": now,
                                 "note": "not judged (smaller cap)"})
        elif source in accept:
            skipped.append({"source": source, "why": f"drop {before} -> {now} accepted by a "
                                                     f"person: {accept[source]}"})
            accepted.append({"source": source, "reason": accept.pop(source), "applied": True,
                             "items": now, "baseline": before})
        else:
            trips.append({"condition": "source_drop", "bound": "min", "source": source,
                          "value": round(now / before, 3), "threshold": scfg["min_source_ratio"],
                          "why": f"{source}: {now} items, compared good run {before} "
                                 "(source broke or changed)"})
    for source, reason in sorted(accept.items()):         # it did not drop
        accepted.append({"source": source, "reason": reason, "applied": False,
                         "items": m["items_per_source"].get(source, 0),
                         "note": "no drop to accept"})
    if skipped:
        m["not_judged"] = skipped
    if accepted:
        m["accepted_drops"] = accepted
    if m["attempted"] >= scfg["min_share_items"]:
        if m["suspect_share"] > scfg["max_suspect_share"]:
            trips.append({"condition": "suspect_share", "bound": "max",
                          "value": m["suspect_share"], "threshold": scfg["max_suspect_share"],
                          "why": "many items held as suspected prompt injection "
                                 "(mass injection or detector misfire)"})
        if m["failed_share"] > scfg["max_failed_share"]:
            trips.append({"condition": "failed_share", "bound": "max",
                          "value": m["failed_share"], "threshold": scfg["max_failed_share"],
                          "why": "many unusable model replies (model broken)"})
    if m["budget_stop"] in BUDGET_STOPS and m["budget_coverage"] < scfg["min_budget_coverage"]:
        trips.append({"condition": "budget_coverage", "bound": "min",
                      "value": m["budget_coverage"], "threshold": scfg["min_budget_coverage"],
                      "why": f"Budget stopped ({m['budget_stop']}) before half of the "
                             "planned items were enriched (model slow or looping)"})
    return trips


def consecutive_halts(conn) -> int:
    """Halted enrich runs in a row, newest first, back to the last good run or
    to the last run that wrote the stop file (abandoned): a later run can only
    exist because a person removed it. A stop file from elsewhere (eval, a
    person, safety.halt) leaves no trace in the database and does NOT reset
    the streak (docs/safe-operation.md)."""
    n = 0
    for run in db.enrich_runs(conn):
        if not db.is_halted(run) or run["meta"]["halt"].get("abandoned"):
            break
        n += 1
    return n


def good_history(conn, limit: int = 50) -> list[dict]:
    """meta["safety"] of the recent good (not halted) enrich runs, newest first."""
    return [r["meta"]["safety"] for r in db.enrich_runs(conn, limit)
            if not db.is_halted(r) and (r.get("meta") or {}).get("safety")]


def gate(conn, meta: dict, items_per_source: dict, n_enriched: int, n_upcoming: int,
         scfg: dict, max_pages: dict | None = None, accept: dict | None = None) -> dict | None:
    """Judge this enrich run before it is stored. Adds meta["safety"] (the
    measures) always and meta["halt"] when a condition trips; returns the
    halt dict or None. Call inside the write transaction that stores the run.

    On the run that reaches abandon_after_halts the stop file is written here,
    before the run (marked abandoned) is committed. If it cannot be written,
    the run is stored with abandoned false and halt["abandon_error"], so the
    streak keeps counting (the next halt tries again); run.py exits 6."""
    m = measure(items_per_source, meta.get("stats") or {}, n_enriched, n_upcoming,
                meta.get("budget") or {}, max_pages)
    meta["safety"] = m
    good = db.latest_enrich_run(conn)
    trips = check(m, good_history(conn), scfg, accept)
    if not trips:
        return None
    n = consecutive_halts(conn) + 1
    live = db.latest_published_run(conn)
    halt = {"reasons": trips, "consecutive": n, "abandoned": False,
            "live_run_id": live["id"] if live else None,
            "last_good_enrich_run_id": good["id"] if good else None}
    if n >= scfg["abandon_after_halts"]:
        try:
            _write_stop(halt, scfg)
            halt["abandoned"] = True
        except OSError as e:
            halt["abandon_error"] = f"{type(e).__name__}: {e}"
    meta["halt"] = halt
    return halt


def _write_stop(halt: dict, scfg: dict) -> Path:
    """The stop file for an abandoning halt (an existing one is kept as it is)."""
    stop = _stop_path(scfg)
    if stop.exists() and not stop.is_file():
        raise IsADirectoryError(f"{stop.as_posix()} exists but is not a file")
    if not stop.is_file():
        stop.write_text(f"abandoned after {halt['consecutive']} halted runs in a row: "
                        + "; ".join(t["condition"] for t in halt["reasons"])
                        + "\nA person must find the cause, then follow 'Re-enabling' in "
                          "docs/safe-operation.md.\n", encoding="utf-8")
    return stop


def abandon_on_eval(report_path: Path, scfg: dict) -> Path | None:
    """Second abandonment trigger: a real-model `run.py eval` whose category
    accuracy is below the test set's threshold (0.80), or where no category
    could be judged at all, writes the stop file. Returns its path if written
    (never overwrites one already there)."""
    report_path = Path(report_path)
    if not report_path.is_file():
        return None
    verdict = json.loads(report_path.read_text(encoding="utf-8")).get("verdict") or {}
    stop = _stop_path(scfg)
    if not verdict.get("category_below_threshold") or stop.is_file():
        return None
    mean = verdict.get("category_mean")
    why = ("no category could be judged (model unreachable or every reply failed)"
           if mean is None else f"real eval category accuracy {mean} is below the threshold (0.80)")
    if stop.exists():                    # not a file: manual_stop refuses on it anyway
        return None
    stop.write_text(f"abandoned: {why}\nA person must find the cause, then follow "
                    "'Re-enabling' in docs/safe-operation.md.\n", encoding="utf-8")
    return stop


def message(halt: dict, run_id: int, n_inputs: int, scfg: dict) -> str:
    lines = [f"HALTED (kill switch): {len(halt['reasons'])} condition(s) tripped; "
             "the published set was NOT replaced and out/ was left as it was."]
    for t in halt["reasons"]:
        lines.append(f"  - {t['condition']}: {t['value']} ({t['bound']} {t['threshold']}): "
                     f"{t['why']}")
    live = halt.get("live_run_id")
    lines.append(f"  {n_inputs} inputs stored in enrich run {run_id} (kept, not published); "
                 + (f"still live: published run {live}" if live else "nothing published yet"))
    lines.append(f"  halted runs in a row: {halt['consecutive']} "
                 f"(autonomous operation is abandoned at {scfg['abandon_after_halts']})")
    if any(t["condition"] == "source_drop" for t in halt["reasons"]):
        lines.append("  a real drop (e.g. a quiet season) can be accepted by a person: "
                     "python run.py enrich --accept-drop SOURCE --accept-reason \"...\"")
    if halt.get("abandoned"):
        lines.append(f"  ABANDONED: stop file {_stop_path(scfg).as_posix()} is in place; "
                     "every crawl/model/publish command refuses until a person deletes it.")
    if halt.get("abandon_error"):
        lines.append(f"  ABANDON FAILED: {halt['consecutive']} halts in a row, but the stop file "
                     f"{_stop_path(scfg).as_posix()} could not be written "
                     f"({halt['abandon_error']}). Autonomous operation is NOT switched off: "
                     "stop any scheduler by hand and create the stop file.")
    return "\n".join(lines)
