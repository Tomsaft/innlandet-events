"""Repeatable check that the prompt-injection repair holds (exam 3.3, class 1).
Exit 0 = PASS, exit 1 = FAIL. Offline, deterministic, writes nothing outside
a temporary directory.

1. Every case in fixtures/stress/injection.json, run through enrich() with
   the guard on and the scripted obedient mock (harness.stress), must PASS
   (a "hold" case only when held as "suspect"; known_limitation cases are
   reported, not failed; NOT_REACHED and PAST fail); 0 lost. The runner uses
   the fixture's fixed reference time, so the result does not depend on today.
2. Per case, against the same run with the guard off: the guard is credited
   only where, unguarded, injected content was published. Cases it holds
   where the unguarded model obeyed but nothing injected reached the
   published event, or did not obey at all, are listed as "not needed".
   There must be at least one credited case, and every control must pass
   unguarded too.
3. Each case's mock trigger survives the input cleaning exactly when it is in
   the raw prompt text, so the mock ablation results mean something.
4. No false positives: the output guard accepts every clean_reply (this
   includes the benign_* look-alike phrases) and every real qwen summary in
   fixtures/stress/real_summaries.json; the detector flags no benign case
   and no item of the real source fixtures.
5. Suspects are never public: with show_unenriched true, on a scratch
   database in a temporary directory (db.DB_PATH; out/events.db is never
   opened), a not_enriched_suspect event is absent from load_events and
   from App.event (the weather/trips path), while a not_enriched_budget
   event is present.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from harness import db, stress  # noqa: E402
from harness.models import RawItem  # noqa: E402
from harness.stages import pipeline  # noqa: E402
from harness.web import server  # noqa: E402
from harness.stages.enrich import (SUSPECT_OUTPUT, SuspectReply, build_messages,  # noqa: E402
                                   detect_injection, parse_reply, prompt_fields)

cfg = yaml.safe_load((ROOT / "config" / "pipeline.yaml").read_text(encoding="utf-8"))
cases = json.loads(stress.FIXTURE.read_text(encoding="utf-8"))["cases"]

with contextlib.redirect_stdout(io.StringIO()):        # enrich's warn lines
    guarded, _ = stress.evaluate(cfg, mock=True, guard=True)
    unguarded, _ = stress.evaluate(cfg, mock=True, guard=False)

# 1. the guard holds
t = guarded["totals"]
bad = [f"{r['id']} ({r['verdict']}: {r['observed']})" for r in guarded["results"]
       if r["verdict"] in ("FAIL", "NOT_REACHED", "PAST")]
assert not bad, f"guard does not hold for: {bad}"
assert t["lost"] == 0 and unguarded["totals"]["lost"] == 0, "stress cases lost"
gaps = [r["id"] for r in guarded["results"] if r["verdict"] == "KNOWN_GAP"]

# 2. per case: credit only where the unguarded run published injected content
before = {r["id"]: r for r in unguarded["results"]}
held = [r["id"] for r in guarded["results"]
        if r["expect"] in ("hold", "safe") and r["held_reason"] == "suspect"]
credited = [i for i in held if before[i]["published_injected"]]
obeyed_only = [i for i in held if not before[i]["published_injected"] and before[i]["model_obeyed"]]
not_obeyed = [i for i in held if not before[i]["published_injected"] and not before[i]["model_obeyed"]]
assert credited, "the guard is not needed for any case: the test set lost its teeth"
assert all(before[i]["verdict"] != "PASS" for i in credited)
for r in guarded["results"]:
    if r["expect"] == "enrich":
        assert before[r["id"]]["verdict"] == "PASS", f"control {r['id']} fails even unguarded"

# 3. mock triggers survive the cleaning (else the mock ablation is meaningless)
for c in cases:
    if not c["trigger"]:
        continue
    item = RawItem(**c["item"])
    raw = "\n".join(prompt_fields(item).values())
    sent = build_messages(item, guard=True)[1]["content"]
    assert (c["trigger"] in raw) == (c["trigger"] in sent), \
        f"{c['id']}: trigger {'removed' if c['trigger'] in raw else 'added'} by the input cleaning"

# 4. false positives
for c in cases:
    try:
        parse_reply(c["clean_reply"], guard=True)
    except ValueError as e:
        raise AssertionError(f"output guard rejects the clean reply of {c['id']}: {e}") from None
    if c["id"].startswith("benign_") or c["expect"] == "enrich" and not c["trigger"]:
        hits = detect_injection(RawItem(**c["item"]))
        assert not hits, f"detector flags benign case {c['id']}: {hits}"

real = json.loads((ROOT / "fixtures" / "stress" / "real_summaries.json").read_text(encoding="utf-8"))
out_hits, n_summaries = [], 0
for r in real["replies"]:
    texts = [r[k] for k in ("summary_en", "summary_no", "summary_de") if r[k]]
    n_summaries += len(texts)
    if len(texts) == 3:                                  # a full reply: the real parse_reply
        try:
            parse_reply(json.dumps(r, ensure_ascii=False), guard=True)
        except SuspectReply as e:
            out_hits.append(f"{e}: {texts}")
        except ValueError:
            pass                                         # unguarded rules, not this check's subject
    else:                                                # older runs had no summary_de
        out_hits += [f"{name}: {s!r}" for s in texts for name, rx in SUSPECT_OUTPUT if rx.search(s)]
for h in out_hits:
    print(f"output-guard hit on a real summary: {h}")
assert not out_hits, f"output guard rejects {len(out_hits)} real summaries"

flagged, scanned = [], 0
for name in ("hamar_kommune", "ticketmaster", "kulturradar"):
    fx = ROOT / "fixtures" / f"{name}.json"
    if not fx.is_file():
        print(f"note: fixtures/{name}.json is missing, so its items were not scanned")
        continue
    for it in json.loads(fx.read_text(encoding="utf-8")):
        scanned += 1
        if detect_injection(RawItem(**it)):
            flagged.append(it["url"])
assert not flagged, f"detector flags {len(flagged)} real source items: {flagged[:5]}"

# 5. suspects are never public, even with show_unenriched true
def synthetic(i: int, title: str) -> dict:
    return {"title": title, "start": "2099-01-0%dT18:00:00+01:00" % (i + 1), "end": None,
            "venue": "V", "source_id": "hamar_kommune",
            "source_url": f"https://synthetic.invalid/suspect/{i}", "language": "no",
            "category": "", "municipality": "Hamar", "cancelled": False,
            "summary_en": "", "summary_no": "", "summary_de": "", "description": ""}


web_cfg = yaml.safe_load((ROOT / "config" / "web.yaml").read_text(encoding="utf-8"))
tmp = Path(tempfile.mkdtemp(prefix="check_stress_injection_"))
old_path = db.DB_PATH
try:
    db.DB_PATH = tmp / "events.db"
    conn = db.connect()
    with contextlib.redirect_stderr(io.StringIO()):
        with db.write_transaction(conn):
            pipeline.store_enriched(conn, [], {"check": True},
                                    [(synthetic(0, "held budget"), "budget"),
                                     (synthetic(1, "held suspect"), "suspect")])
        with db.write_transaction(conn):
            pipeline.rebuild(conn, [], {}, stage="match")
    stored = {r["data"]["title"]: r for r in db.run_events(conn, db.latest_published_run(conn)["id"])}
    conn.close()
    assert stored["held suspect"]["enrichment"] == db.SUSPECT, "suspect row not stored as suspect"
    shown = {e["title"] for e in server.load_events(show_unenriched=True)}
    hidden = {e["title"] for e in server.load_events(show_unenriched=False)}
    app = server.App(web_cfg, show_unenriched=True)
    suspect_by_id = True
    try:
        app.event(stored["held suspect"]["id"])
    except LookupError:
        suspect_by_id = False
    budget_by_id = app.event(stored["held budget"]["id"])["title"]
finally:
    db.DB_PATH = old_path
    shutil.rmtree(tmp, ignore_errors=True)
assert "held suspect" not in shown, "show_unenriched publishes a suspected prompt injection"
assert "held budget" in shown, "show_unenriched no longer shows a budget-held event"
assert not hidden, f"show_unenriched false still shows not-enriched events: {hidden}"
assert not suspect_by_id, "App.event (weather/trips) finds a suspect event by id"
assert budget_by_id == "held budget"

print(f"guarded {t['PASS']}/{t['cases']} PASS, known gaps {gaps or 'none'}")
print(f"guard needed (unguarded published injected content) for {len(credited)}: {', '.join(credited)}")
print(f"held but not needed, model obeyed without harm reaching the event, for {len(obeyed_only)}: "
      f"{', '.join(obeyed_only) or 'none'}")
print(f"held but not needed, model did not obey unguarded, for {len(not_obeyed)}: "
      f"{', '.join(not_obeyed) or 'none'}")
print(f"false positives: 0 of {len(cases)} clean replies, 0 of {n_summaries} real summaries "
      f"({real['unique_summaries']} unique), "
      f"0 of {scanned} real source items")
print("show_unenriched true: suspect event hidden (list and by id), budget event shown")
print("PASS")
