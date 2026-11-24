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
from datetime import datetime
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

run = con.execute("SELECT * FROM runs WHERE stage = 'enrich' "
                  "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert run, "no 'enrich' run in the database"
meta = json.loads(run["meta"] or "{}")
for k in ("model", "temperature", "budget", "stats"):
    assert k in meta, f"enrich run meta lacks {k!r}"
assert meta["model"] and meta["temperature"] is not None, "enrich meta: model/temperature empty"

rows = con.execute("SELECT id, source_id, data FROM events WHERE run_id = ?",
                   (run["id"],)).fetchall()
con.close()
events = [json.loads(r["data"]) for r in rows]
assert all(r["source_id"] == e.get("source_id") for r, e in zip(rows, events)), \
    "events.source_id column differs from the data JSON"
assert len({r["id"] for r in rows}) == len(rows), "duplicate event ids in the enrich run"
assert run["input"] == len(rows), f"runs.input {run['input']} != {len(rows)} stored events"

def usable_start(e):
    try:
        datetime.fromisoformat(e["start"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


raw = {r["url"] for r in json.loads(FIXTURE.read_text(encoding="utf-8"))}
hamar = [e for e in events if e.get("source_id") == SOURCE_ID]
good = [e for e in hamar if usable_start(e)]
bad = [e for e in hamar if not usable_start(e)]
assert len(good) >= 5, f"expected >= 5 {SOURCE_ID} events, got {len(good)}"
for e in good:
    assert e["source_url"] in raw, f"event not traceable to fixture: {e['source_url']}"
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
