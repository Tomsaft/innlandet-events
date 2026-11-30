"""SQLite check for the enrich stage. Exit 0 = PASS, exit 1 = FAIL.

Reads out/events.db read-only with sqlite3 directly (not harness.db), so it
stays independent of the code it checks. Another database: pass its path as
the first argument or in EVENTS_DB.
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = Path(sys.argv[1] if len(sys.argv) > 1 else
          os.environ.get("EVENTS_DB") or ROOT / "out" / "events.db")
FIXTURE = ROOT / "fixtures" / "hamar_kommune.json"
SOURCE_ID = "hamar_kommune"

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+47|(?<!\d)\d{8}(?!\d)|(?<!\d)\d{2}(?: \d{2}){3}(?!\d)")
# Links are not contact data: ids in a URL path (e.g. hoopla.no/event/54092955/)
# look like phone numbers, so URLs are removed before the PII search.
URL = re.compile(r"https?://\S+")


def strings(obj):
    if isinstance(obj, str):
        yield URL.sub(" ", obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


assert DB.is_file(), f"no database at {DB}: run the pipeline first"
con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
assert "enrichment" in [c[1] for c in con.execute("PRAGMA table_info(events)")], \
    "database predates the enrichment column; run the pipeline"

run = con.execute("SELECT * FROM runs WHERE stage = 'enrich' "
                  # a run halted by the kill switch is never published (harness/safety.py)
                  "AND json_extract(COALESCE(meta, '{}'), '$.halt') IS NULL "
                  "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert run, "no 'enrich' run in the database"
meta = json.loads(run["meta"] or "{}")
for k in ("model", "temperature", "budget", "stats"):
    assert k in meta, f"enrich run meta lacks {k!r}"
assert meta["model"] and meta["temperature"] is not None, "enrich meta: model/temperature empty"

rows = con.execute("SELECT id, source_id, data, enrichment FROM events WHERE run_id = ?",
                   (run["id"],)).fetchall()
con.close()
events = [json.loads(r["data"]) for r in rows]
assert all(r["source_id"] == e.get("source_id") for r, e in zip(rows, events)), \
    "events.source_id column differs from the data JSON"
assert len({r["id"] for r in rows}) == len(rows), "duplicate event ids in the enrich run"
assert run["input"] == len(rows), f"runs.input {run['input']} != {len(rows)} stored events"

# Nothing upcoming may disappear in enrich: every upcoming item of every source
# fixture is stored, enriched or not (past items are only counted in stats).
status = [r["enrichment"] or "enriched" for r in rows]
STATUSES = ("enriched", "not_enriched_budget", "not_enriched_failed", "not_enriched_limit",
            "not_enriched_suspect")
assert all(st in STATUSES for st in status), "unknown enrichment status"


def _dt(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def upcoming(item, now):
    """Same rule as enrich: an unparsable start counts as upcoming."""
    start = _dt(item.get("start"))
    if start is None:
        return True
    return ((_dt(item.get("end")) if item.get("end") else None) or start) >= now


now = datetime.now(timezone.utc)
stored = {(e.get("source_url"), e.get("start") or "") for e in events}
for name in ("hamar_kommune", "ticketmaster", "kulturradar"):
    fx = ROOT / "fixtures" / f"{name}.json"
    if not fx.is_file():
        continue
    for item in json.loads(fx.read_text(encoding="utf-8")):
        if upcoming(item, now):
            assert (item["url"], item.get("start") or "") in stored, \
                f"upcoming {name} item missing from the database: {item['url']}"

# Counts agree with the stats in runs.meta (= out/run.json).
stats = meta["stats"]
by = {}
for e, st in zip(events, status):
    k = (st, e.get("source_id"))
    by[k] = by.get(k, 0) + 1
others = ("ticketmaster", "kulturradar")
assert sum(n for (st, sid), n in by.items() if st == "enriched" and sid not in others) \
    == stats["events"], "enriched Hamar events != stats.events"
for sid in others:
    assert by.get(("enriched", sid), 0) == stats.get(f"{sid}_events", 0), \
        f"enriched {sid} events != stats.{sid}_events"
budget = {sid: n for (st, sid), n in by.items() if st == "not_enriched_budget"}
assert budget == stats["not_enriched_budget"], \
    f"not_enriched_budget per source {budget} != stats {stats['not_enriched_budget']}"
assert sum(n for (st, _), n in by.items() if st == "not_enriched_failed") == stats["failed"], \
    "not_enriched_failed events != stats.failed"
# Held back by the prompt-injection guard (stats key present only when > 0).
assert sum(n for (st, _), n in by.items() if st == "not_enriched_suspect")     == stats.get("suspect", 0), "not_enriched_suspect events != stats.suspect"

def usable_start(e):
    try:
        datetime.fromisoformat(e["start"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


raw = {r["url"] for r in json.loads(FIXTURE.read_text(encoding="utf-8"))}
# Every stored Hamar event (enriched or not) comes from the fixture.
for e, st in zip(events, status):
    if e.get("source_id") == SOURCE_ID:
        assert e["source_url"] in raw, f"event not traceable to fixture: {e['source_url']}"
# The export rules concern ENRICHED events only (only those reach out/events.json):
# good = exportable, bad = unparsable start, counted in unparsable_start_not_exported.
# The >= 5 gate is on enriched Hamar events, as in eval/check_enrich.py, so
# `--limit` below 5 fails here exactly as it fails there.
hamar = [e for e, st in zip(events, status)
         if e.get("source_id") == SOURCE_ID and st == "enriched"]
good = [e for e in hamar if usable_start(e)]
bad = [e for e in hamar if not usable_start(e)]
assert len(good) >= 5, f"expected >= 5 enriched {SOURCE_ID} events, got {len(good)}"
# An unparsable start may be stored (it is published as skipped later) but must
# stay out of out/events.json, whose eval/ checks parse every start.
assert meta["stats"].get("unparsable_start_not_exported", 0) == len(bad), \
    "stats.unparsable_start_not_exported does not match the stored events"
EXPORT = ROOT / "out" / "events.json"
if bad and EXPORT.is_file():
    exported = json.loads(EXPORT.read_text(encoding="utf-8"))
    assert not any(not usable_start(e) for e in exported),         "out/events.json contains an event with an unparsable start"

for e in events:
    for t in strings(e):
        assert not EMAIL.search(t), f"email in {e.get('source_url')}"
        assert not PHONE.search(t), f"phone-like number in {e.get('source_url')}"

print("PASS")
