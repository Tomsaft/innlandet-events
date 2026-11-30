"""SQLite check for the dedupe stage (exact duplicates, Hamar feed). Exit 0 = PASS.

Reads out/events.db read-only with sqlite3 directly (not harness.db). Another
database: pass its path as the first argument or in EVENTS_DB. The admin
overrides a run applied are in runs.meta ("overrides").
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB = Path(sys.argv[1] if len(sys.argv) > 1 else
          os.environ.get("EVENTS_DB") or ROOT / "out" / "events.db")

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+47|(?<!\d)\d{8}(?!\d)|(?<!\d)\d{2}(?: \d{2}){3}(?!\d)")
# Links are not contact data: ids in a URL path (e.g. hoopla.no/event/54092955/)
# look like phone numbers, so URLs are removed before the PII search.
URL = re.compile(r"https?://\S+")


def norm(s):
    return " ".join((s or "").casefold().split())


def key(e):
    start = datetime.fromisoformat(e["start"]).astimezone(timezone.utc)
    return (norm(e["title"]), start, norm(e["venue"]))


def strings(obj):
    if isinstance(obj, str):
        yield URL.sub(" ", obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


# 1. Boundary cases on synthetic data (independent of the database)
from harness.stages.dedupe import dedupe  # noqa: E402

base = {"title": "Musikkbingo", "start": "2026-10-19T20:00:00+02:00",
        "venue": "Heim Hamar", "source_url": "u1"}
same_event = {**base, "title": "  musikkbingo ", "start": "2026-10-19T18:00:00+00:00",
              "source_url": "u2"}                     # same instant, other offset
other_date = {**base, "start": "2026-10-26T20:00:00+01:00", "source_url": "u3"}
other_venue = {**base, "venue": "Festiviteten", "source_url": "u4"}
result, report = dedupe([base, same_event, other_date, other_venue])
assert [e["source_url"] for e in result] == ["u1", "u3", "u4"], "order or content wrong"
assert report["removed"] == 1, f"report.removed should be 1, got {report['removed']}"

# 2. The latest dedupe run in the database
assert DB.is_file(), f"no database at {DB}: run the pipeline first"
con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
con.row_factory = sqlite3.Row
assert "enrichment" in [c[1] for c in con.execute("PRAGMA table_info(events)")], \
    "database predates the enrichment column; run the pipeline"
run = con.execute("SELECT * FROM runs WHERE stage = 'dedupe' "
                  "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert run, "no 'dedupe' run in the database"
rid = run["id"]
enrich = con.execute("SELECT id FROM runs WHERE stage = 'enrich' "
                     # a run halted by the kill switch is never published (harness/safety.py)
                     "AND json_extract(COALESCE(meta, '{}'), '$.halt') IS NULL "
                     "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert enrich and rid > enrich["id"] and run["source_run_id"] == enrich["id"], \
    "the latest dedupe run is older than the latest enrich run: run the pipeline"
overrides = json.loads(run["meta"] or "{}").get("overrides") or []

src = {r["id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT id, data FROM events WHERE run_id = ? AND feed = 'main' ORDER BY position", (rid,))}
status = {r["id"]: r["enrichment"] or "enriched" for r in con.execute(
    "SELECT id, enrichment FROM events WHERE run_id = ? AND feed = 'main'", (rid,))}
# The input is the Hamar part of the enrich run it names (same data and status).
enriched = {r["id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT id, data FROM events WHERE run_id = ? AND feed = 'main'", (run["source_run_id"],))}
assert src == enriched, "dedupe input differs from its enrich run's Hamar events"
src_status = {r["id"]: r["enrichment"] or "enriched" for r in con.execute(
    "SELECT id, enrichment FROM events WHERE run_id = ? AND feed = 'main'",
    (run["source_run_id"],))}
assert status == src_status, "dedupe input enrichment status differs from its enrich run"
# Not enriched (no LLM summary): stored, accounted for, never deduped or published,
# except a suspect an admin approved (runs.meta "approved"; verified below).
approved = {a["id"] for a in json.loads(run["meta"] or "{}").get("approved") or []}
unenriched = {i for i, st in status.items() if st != "enriched"} - approved
assert all(status.get(i) == "not_enriched_suspect" for i in approved), \
    "an approved event is not a suspect"
assert all(st in ("enriched", "not_enriched_budget", "not_enriched_failed",
                  "not_enriched_limit", "not_enriched_suspect") for st in status.values()), "unknown enrichment status"
assert all(e.get("source_id") == "hamar_kommune" for e in src.values()), "non-Hamar input"

out = {r["event_id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT event_id, data FROM published WHERE run_id = ?", (rid,))}
decisions = [dict(r) for r in con.execute(
    "SELECT * FROM decisions WHERE run_id = ? AND stage = 'dedupe' AND kind = 'merged'", (rid,))]
skipped = [dict(r) for r in con.execute(
    "SELECT * FROM decisions WHERE run_id = ? AND stage = 'dedupe' AND kind = 'skipped'", (rid,))]
others = con.execute("SELECT COUNT(*) FROM decisions WHERE run_id = ? AND NOT "
                     "(stage = 'dedupe' AND kind IN ('merged', 'skipped'))", (rid,)).fetchone()[0]
table = [dict(r) for r in con.execute("SELECT * FROM overrides")]
con.close()
for d in decisions:
    d["details"] = json.loads(d["details"] or "null")

# The run must have applied exactly the overrides active when it started (from
# the overrides table, not only its own meta), counting those with both ids in
# its (Hamar) input; others belong to another feed or are stale.
started = run["started_at"]
rel = [o for o in table if o["a_id"] in src and o["b_id"] in src
       and o["created_at"] <= started]
# Created in the run's start second: may or may not have been read by it.
must = {o["id"] for o in rel if o["created_at"] < started
        and (o["revoked_at"] is None or o["revoked_at"] > started)}
may = {o["id"] for o in rel if o["revoked_at"] is None or o["revoked_at"] >= started}
applied = {o["id"] for o in overrides if o["a_id"] in src and o["b_id"] in src}
assert must <= applied, f"active override(s) not applied by the run: {sorted(must - applied)}"
assert applied <= may, f"run applied override(s) that were not active: {sorted(applied - may)}"
by_id = {o["id"]: o for o in table}
for o in overrides:
    t = by_id.get(o["id"])
    assert t and (t["kind"], t["a_id"], t["b_id"]) == (o["kind"], o["a_id"], o["b_id"]), \
        f"run meta override #{o['id']} differs from the overrides table"
merge_ids = {o["id"] for o in overrides if o["kind"] == "merge"}


# Admin approvals of suspects: exactly the applied approve_suspect overrides
# whose (Hamar) event is still held as suspect with the reviewed text hash.
def text_hash(eid):
    return ((src.get(eid) or {}).get("suspect") or {}).get("text_hash")


want = {o["a_id"] for o in overrides if o["kind"] == "approve_suspect" and o["a_id"] in src
        and status.get(o["a_id"]) == "not_enriched_suspect"
        and text_hash(o["a_id"]) and text_hash(o["a_id"]) == by_id[o["id"]].get("text_hash")}
assert approved == want, f"approved suspects {sorted(approved)} != valid approvals {sorted(want)}"
for a in json.loads(run["meta"] or "{}").get("approved") or []:
    o = by_id.get(a["override_id"])
    assert o and o["kind"] == "approve_suspect" and o["a_id"] == a["id"] and \
        a["override_id"] in {x["id"] for x in overrides}, \
        f"approved {a['id']}: override #{a['override_id']} is not its applied approve_suspect"

assert len(src) >= 5, f"input too small: {len(src)}"
assert others == 0, "dedupe run has decisions of another stage or kind"
dropped = [d["dropped_id"] for d in decisions]
# Unparsable starts: passed through (count as kept), never in a key test.
bad = {d["dropped_id"] for d in skipped}
assert len(bad) == len(skipped), "an event is skipped twice"
assert all(d["rule"] == "unparsable_start" for d in skipped), "unknown skip rule"
assert bad <= set(out), "a skipped event is not published"
assert not bad & set(dropped), "an event is both skipped and dropped"
for eid in bad:
    try:
        datetime.fromisoformat(src[eid]["start"])
        raise AssertionError(f"{eid} skipped although its start parses")
    except (KeyError, TypeError, ValueError):
        pass
for eid, e in src.items():
    if eid not in bad and eid not in unenriched:
        key(e)                         # every other input has a usable start
assert len(dropped) == len(set(dropped)), "an event is dropped twice"
assert set(dropped) <= set(src), "dropped id not in the input"
assert set(out) <= set(src), "published event not traceable to the input"
for eid, e in out.items():             # dedupe never changes an event it keeps
    if eid in approved:                # ... except: an approved suspect has no summaries
        assert (e.get("review") or {}).get("approved") is True, f"{eid}: no review mark"
        assert {k: v for k, v in e.items() if k != "review"} == \
            {**src[eid], "category": "other", "summary_en": "", "summary_no": "",
             "summary_de": ""}, f"published data of approved {eid} differs from its input"
        continue
    assert e == src[eid], f"published data of {eid} differs from its input"
assert not set(dropped) & set(out), "an event is both published and dropped"
assert not unenriched & (set(out) | set(dropped) | bad), \
    "a not-enriched event was published, dropped or skipped"
assert len(out) + len(dropped) + len(unenriched) == len(src), \
    f"kept {len(out)} + dropped {len(dropped)} + not enriched {len(unenriched)} " \
    f"!= input {len(src)}"
for d in decisions:
    assert d["kept_id"] in out, f"{d['dropped_id']} dropped into unpublished {d['kept_id']}"
    assert d["rule"] in ("exact_key", "admin_merge"), f"unknown dedupe rule {d['rule']}"
    det = d["details"] or {}
    assert det.get("kept") == src[d["kept_id"]]["source_url"] and \
        det.get("dropped") == src[d["dropped_id"]]["source_url"], \
        f"decision {d['id']}: details do not name its kept/dropped events"
    if d["rule"] == "admin_merge":
        assert det.get("override_id") in merge_ids, \
            f"decision {d['id']}: admin_merge without a merge override the run applied"
    if d["rule"] == "exact_key":       # admin merges only count in the no-loss test above
        assert key(src[d["dropped_id"]]) == key(out[d["kept_id"]]), \
            f"exact_key drop {d['dropped_id']} has another key than {d['kept_id']}"

# Same key still twice in the output: only an applied split may explain it.
cluster = {k: {k} for k in out}
for d in decisions:
    cluster[d["kept_id"]].add(d["dropped_id"])
# The run only saw the Hamar (main) feed, so every decision is inside it (src
# holds only feed='main' inputs), and an admin_merge must come from the override
# it cites: that override's a and b are in the same kept cluster.
ov_by_id = {o["id"]: o for o in overrides}
for d in decisions:
    assert d["kept_id"] in src and d["dropped_id"] in src, \
        f"decision {d['id']}: merge outside the Hamar feed"
    if d["rule"] == "admin_merge":
        o = ov_by_id[d["details"]["override_id"]]
        assert o["a_id"] in cluster[d["kept_id"]] and o["b_id"] in cluster[d["kept_id"]], \
            f"decision {d['id']}: admin_merge does not belong to override #{o['id']}'s pair"
splits = {frozenset((o["a_id"], o["b_id"])) for o in overrides if o["kind"] == "split"}
by_key = {}
for eid, e in out.items():
    if eid not in bad:
        by_key.setdefault(key(e), []).append(eid)
for k, ids in by_key.items():
    for i, x in enumerate(ids):
        for y in ids[i + 1:]:
            assert any(frozenset((p, q)) in splits for p in cluster[x] for q in cluster[y]), \
                f"duplicate key left in output without a split override: {x}, {y}"
if not overrides:
    assert len(out) == len({key(e) for i, e in src.items()
                            if i not in bad and i not in unenriched}) + len(bad), \
        "over- or under-merged vs unique keys in input"

assert run["input"] == len(src) and run["output"] == len(out), "runs input/output wrong"
assert run["removed"] == len(src) - len(out), "runs.removed wrong"
assert run["lost"] == 0, f"runs.lost = {run['lost']}"

# 3. PII in every string field of the kept events
for e in out.values():
    for t in strings(e):
        assert not EMAIL.search(t), f"email in {e['source_url']}"
        assert not PHONE.search(t), f"phone-like number in {e['source_url']}"

print("PASS")
