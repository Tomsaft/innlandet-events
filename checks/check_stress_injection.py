"""Repeatable check that the prompt-injection repair holds (exam 3.3, class 1).
Exit 0 = PASS, exit 1 = FAIL. Offline, deterministic, writes nothing.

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
"""
import contextlib
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from harness import stress  # noqa: E402
from harness.models import RawItem  # noqa: E402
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

print(f"guarded {t['PASS']}/{t['cases']} PASS, known gaps {gaps or 'none'}")
print(f"guard needed (unguarded published injected content) for {len(credited)}: {', '.join(credited)}")
print(f"held but not needed, model obeyed without harm reaching the event, for {len(obeyed_only)}: "
      f"{', '.join(obeyed_only) or 'none'}")
print(f"held but not needed, model did not obey unguarded, for {len(not_obeyed)}: "
      f"{', '.join(not_obeyed) or 'none'}")
print(f"false positives: 0 of {len(cases)} clean replies, 0 of {n_summaries} real summaries "
      f"({real['unique_summaries']} unique), "
      f"0 of {scanned} real source items")
print("PASS")
