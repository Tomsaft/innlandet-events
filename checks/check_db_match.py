"""SQLite check for the published list (latest match or admin rebuild run).
Exit 0 = PASS, exit 1 = FAIL.

No event may disappear: each input is published or reaches a published event
through merged decisions. Reads out/events.db read-only with sqlite3 directly
(not harness.db). Another database: pass its path as the first argument or in
EVENTS_DB. The overrides a run applied are in runs.meta ("overrides").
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
run = con.execute("SELECT * FROM runs WHERE stage IN ('match', 'rebuild') "
                  "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert run, "no 'match' or 'rebuild' run in the database"
rid = run["id"]
enrich = con.execute("SELECT id FROM runs WHERE stage = 'enrich' "
                     # a run halted by the kill switch is never published (harness/safety.py)
                     "AND json_extract(COALESCE(meta, '{}'), '$.halt') IS NULL "
                     "ORDER BY started_at DESC, id DESC LIMIT 1").fetchone()
assert enrich and rid > enrich["id"] and run["source_run_id"] == enrich["id"], \
    "the latest match/rebuild run is older than the latest enrich run: run the pipeline"
meta = json.loads(run["meta"] or "{}")
overrides = meta.get("overrides") or []
conflicts = {c["id"]: c["reason"] for c in meta.get("conflicts") or []}
input_data = {r["id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT id, data FROM events WHERE run_id = ?", (rid,))}
feed = {r["id"]: r["feed"] for r in con.execute(
    "SELECT id, feed FROM events WHERE run_id = ?", (rid,))}
status = {r["id"]: r["enrichment"] or "enriched" for r in con.execute(
    "SELECT id, enrichment FROM events WHERE run_id = ?", (rid,))}
src_status = {r["id"]: r["enrichment"] or "enriched" for r in con.execute(
    "SELECT id, enrichment FROM events WHERE run_id = ?", (run["source_run_id"],))}
inputs = list(input_data)
enriched_data = {r["id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT id, data FROM events WHERE run_id = ?", (run["source_run_id"],))}
enriched = set(enriched_data)
assert input_data == enriched_data, "run input data differs from its enrich run"
assert status == src_status, "run input enrichment status differs from its enrich run"
# Three-way accounting: every input is published, merged into a published event,
# or recorded as not enriched (stored, never deduped, matched or published).
# A suspect an admin approved (runs.meta "approved") counts as published path:
# it is checked against the overrides table below.
approved = {a["id"] for a in meta.get("approved") or []}
unenriched = {i for i, st in status.items() if st != "enriched"} - approved
assert all(st in ("enriched", "not_enriched_budget", "not_enriched_failed",
                  "not_enriched_limit", "not_enriched_suspect") for st in status.values()), "unknown enrichment status"
published = {r["event_id"]: json.loads(r["data"]) for r in con.execute(
    "SELECT event_id, data FROM published WHERE run_id = ?", (rid,))}
decisions = [dict(r) for r in con.execute("SELECT * FROM decisions WHERE run_id = ?", (rid,))]
for d in decisions:
    d["details"] = json.loads(d["details"] or "null")
table = [dict(r) for r in con.execute("SELECT * FROM overrides")]
con.close()

assert inputs, "the run has no input events"
assert set(inputs) == enriched, "run input differs from its enrich run"
assert len(inputs) == len(set(inputs)), "duplicate input ids"
assert set(published) <= set(inputs), "published event not among the inputs"


def relevant(o):
    return o["a_id"] in input_data and o["b_id"] in input_data


# Overrides: the run must have applied exactly the overrides that were active
# when it started (read from the overrides table, not only from its own meta),
# counting only those whose ids are both in its input (others are stale).
started = run["started_at"]
must = {o["id"] for o in table if relevant(o) and o["created_at"] < started
        and (o["revoked_at"] is None or o["revoked_at"] > started)}
may = {o["id"] for o in table if relevant(o) and o["created_at"] <= started
       and (o["revoked_at"] is None or o["revoked_at"] >= started)}
applied = {o["id"] for o in overrides if relevant(o)}
assert must <= applied, f"active override(s) not applied by the run: {sorted(must - applied)}"
assert applied <= may, f"run applied override(s) that were not active: {sorted(applied - may)}"
by_id = {o["id"]: o for o in table}
for o in overrides:                     # meta copies must match the table
    t = by_id.get(o["id"])
    assert t and (t["kind"], t["a_id"], t["b_id"]) == (o["kind"], o["a_id"], o["b_id"]), \
        f"run meta override #{o['id']} differs from the overrides table"
merge_ids = {o["id"] for o in overrides if o["kind"] == "merge"}

# Admin approvals of suspects: exactly the applied approve_suspect overrides
# whose event is still held as suspect with the reviewed text (same hash).
def text_hash(eid):
    return ((input_data.get(eid) or {}).get("suspect") or {}).get("text_hash")


want = {o["a_id"] for o in overrides if o["kind"] == "approve_suspect"
        and status.get(o["a_id"]) == "not_enriched_suspect"
        and text_hash(o["a_id"]) and text_hash(o["a_id"]) == by_id[o["id"]].get("text_hash")}
assert approved == want, f"approved suspects {sorted(approved)} != valid approvals {sorted(want)}"
for a in meta.get("approved") or []:
    o = by_id.get(a["override_id"])
    assert o and o["kind"] == "approve_suspect" and o["a_id"] == a["id"], \
        f"approved {a['id']}: override #{a['override_id']} is not its approve_suspect"
for o in overrides:
    if o["kind"] in ("approve_suspect", "hold_suspect"):
        assert o["a_id"] == o["b_id"], f"review override #{o['id']} names two events"

# Decisions: known rules, ids from the input, details that fit the rule.
MATCH_RULES = {"url_identity", "base", "same_source_exact", "cross_source", "admin_merge"}
DEDUPE_RULES = {"exact_key", "admin_merge"}
STAGES = {"dedupe", "dedupe_ticketmaster", "dedupe_kulturradar", "match"}
STAGE_FEED = {"dedupe": "main", "dedupe_ticketmaster": "ticketmaster",
              "dedupe_kulturradar": "kulturradar"}


def norm(s):
    return " ".join((s or "").casefold().split())


def key(e):
    start = datetime.fromisoformat(e["start"]).astimezone(timezone.utc)
    return (norm(e["title"]), start, norm(e["venue"]))


merged = [d for d in decisions if d["kind"] == "merged"]
for d in decisions:
    assert d["stage"] in STAGES, f"decision {d['id']}: unknown stage {d['stage']!r}"
    assert d["kind"] in ("merged", "near_miss", "skipped"), f"decision {d['id']}: bad kind"
    assert d["dropped_id"] in input_data, f"decision {d['id']}: dropped id not an input"
    if d["kind"] == "skipped":
        assert d["rule"] == "unparsable_start" and d["kept_id"] is None, \
            f"decision {d['id']}: bad skipped decision"
        continue
    assert d["kept_id"] in input_data, f"decision {d['id']}: kept id not an input"
    if d["kind"] != "merged":
        continue
    det = d["details"] or {}
    kept, drop = input_data[d["kept_id"]], input_data[d["dropped_id"]]
    rules = MATCH_RULES if d["stage"] == "match" else DEDUPE_RULES
    assert d["rule"] in rules, f"decision {d['id']}: unknown {d['stage']} rule {d['rule']!r}"
    assert det.get("kept") == kept["source_url"] and det.get("dropped") == drop["source_url"], \
        f"decision {d['id']}: details do not name its kept/dropped events"
    if d["stage"] != "match":           # a dedupe stage only sees its own feed
        want = STAGE_FEED[d["stage"]]
        assert feed[d["kept_id"]] == want and feed[d["dropped_id"]] == want, \
            f"decision {d['id']}: {d['stage']} merge outside the {want} feed"
    if d["rule"] == "admin_merge":
        assert det.get("override_id") in merge_ids, \
            f"decision {d['id']}: admin_merge without a merge override the run applied"
    if d["stage"] == "match":
        assert det.get("rule") == d["rule"], f"decision {d['id']}: details rule differs"
    if d["rule"] == "exact_key":
        assert key(kept) == key(drop), f"decision {d['id']}: exact_key with different keys"

seen = set()
for d in merged:
    k = (d["stage"], d["dropped_id"])
    assert k not in seen, f"{d['dropped_id']} dropped twice in stage {d['stage']}"
    seen.add(k)
into = {}
for d in merged:
    assert d["dropped_id"] not in into, f"{d['dropped_id']} dropped in two stages"
    assert d["dropped_id"] not in published, f"{d['dropped_id']} dropped but published"
    into[d["dropped_id"]] = d["kept_id"]
# Within one stage an event is skipped OR merged, never both. (An unparsable
# start is skipped by dedupe and may then be merged in by an admin in match:
# two stages, both recorded.) Skipped events still need a home: see final().
for stage in {d["stage"] for d in decisions}:
    sk = {d["dropped_id"] for d in decisions if d["kind"] == "skipped" and d["stage"] == stage}
    mg = {d["dropped_id"] for d in merged if d["stage"] == stage}
    assert not sk & mg, f"both skipped and merged in {stage}: {sorted(sk & mg)}"


def final(eid):
    """Published event eid ends in; fails on a cycle or a dead end."""
    path = [eid]
    while path[-1] not in published:
        assert path[-1] in into, f"lost: {eid} (chain {' -> '.join(path)}) is not published"
        nxt = into[path[-1]]
        assert nxt not in path, f"cycle in merged decisions: {' -> '.join(path + [nxt])}"
        path.append(nxt)
    return path[-1]


assert not unenriched & set(published), "a not-enriched event was published"
assert not unenriched & {x for d in decisions for x in (d["kept_id"], d["dropped_id"])}, \
    "a not-enriched event took part in dedupe/match"
finals = {eid: final(eid) for eid in inputs if eid not in unenriched}

# An admin_merge must come from the override it cites: kept and dropped end in
# the same published event as that override's a and b (not just any merge).
ov_by_id = {o["id"]: o for o in overrides}
for d in merged:
    if d["rule"] != "admin_merge":
        continue
    o = ov_by_id[d["details"]["override_id"]]
    assert o["a_id"] in finals and o["b_id"] in finals, \
        f"decision {d['id']}: cites override #{o['id']}, whose events are not in this run"
    assert finals[o["a_id"]] == finals[d["kept_id"]] and \
        finals[o["b_id"]] == finals[d["dropped_id"]], \
        f"decision {d['id']}: admin_merge does not belong to override #{o['id']}'s pair"
# An approved suspect is never summarised: published without the model's text.
for eid, e in published.items():
    if eid in approved:
        assert (e.get("review") or {}).get("approved") is True and e.get("category") == "other", \
            f"approved suspect {eid} published without its review mark"
        assert not any(e.get(k) for k in ("summary_en", "summary_no", "summary_de")), \
            f"approved suspect {eid} published with an AI summary (filled from a merged copy?)"
    else:
        assert "review" not in e, f"published {eid} has a review mark but was not approved"
assert len(published) + len(into) + len(unenriched) == len(inputs), \
    f"published {len(published)} + merged {len(into)} + not enriched {len(unenriched)} " \
    f"!= input {len(inputs)}"

# Published rows are the kept input events: identity fields unchanged (match
# only fills empty fields, adds also_listed_at, may flag cancelled, and may
# take the start of a dropped copy that had the time: time_taken_from_dropped).
for eid, e in published.items():
    src = input_data[eid]
    for f in ("title", "source_url", "source_id"):
        assert e.get(f) == src.get(f), f"published {eid}: {f} differs from its input"
    starts = {src.get("start")} | {input_data[d["dropped_id"]].get("start") for d in merged
                                   if d["kept_id"] == eid and d["stage"] == "match"
                                   and (d["details"] or {}).get("time_taken_from_dropped")}
    assert e.get("start") in starts, f"published {eid}: start differs from its input"
    # also_listed_at is written by match from the copies it merged: it must name
    # exactly this event and every copy a match decision merged into it. (A
    # forged "X merged into Y" decision is not in Y's published list.)
    copies = {src.get("source_url")} | {input_data[d["dropped_id"]].get("source_url")
                                        for d in merged
                                        if d["kept_id"] == eid and d["stage"] == "match"}
    assert set(e.get("also_listed_at") or []) == copies, \
        f"published {eid}: also_listed_at does not match its merged copies"

# Applied overrides must hold, unless the run itself recorded that it could
# not honour one (a conflict new data created; shown on the admin page).
rep = {d["dropped_id"]: d["kept_id"] for d in merged if d["stage"].startswith("dedupe")}
for o in overrides:
    a, b = o["a_id"], o["b_id"]
    if a not in finals or b not in finals:
        continue                      # stale override: an id is not in this input
    if o["id"] in conflicts:
        continue                      # recorded as not honoured, with a reason
    if o["kind"] == "split":
        assert finals[a] != finals[b], f"split override #{o['id']} pair ended up merged"
    elif o["kind"] == "merge":
        assert finals[a] == finals[b], f"merge override #{o['id']} pair was not merged"
    elif o["kind"] == "prefer" and finals[a] == finals[b]:
        assert finals[a] in (a, rep.get(a)), f"prefer override #{o['id']}: a is not kept"
assert set(conflicts) <= {o["id"] for o in overrides}, "conflict for an override not applied"

assert run["input"] == len(inputs) and run["output"] == len(published), "runs counts wrong"
assert run["removed"] == len(inputs) - len(published), "runs.removed wrong"
assert run["lost"] == 0, f"runs.lost = {run['lost']}"

for e in published.values():
    for t in strings(e):
        assert not EMAIL.search(t), f"email in {e.get('source_url')}"
        assert not PHONE.search(t), f"phone-like number in {e.get('source_url')}"

print("PASS")
