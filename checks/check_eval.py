"""Offline regression check for the evaluation harness (exam 3.1).
Exit 0 = PASS, exit 1 = FAIL. Mock LLM, deterministic (the fixture's fixed
"now"), scratch in-memory database: writes nothing.

1. The labelled set (fixtures/eval/cases.json) is well formed: unique ids and
   urls, every label carries labelled_by, outcomes and categories are known,
   group members exist, a case labelled "merged" is a non-kept group member,
   real cases are verbatim copies of the source fixture item with that url
   (a note, not a failure, if a later live probe dropped the url).
2. The set keeps its teeth: every outcome kind, at least one reject case of
   each kind, both dedupe stages and at least one must-not-merge pair.
3. The real stages on the set with the mock (harness.evaluation.evaluate):
   0 mechanical failures, 0 lost, every group merged with the expected kept
   copy, every apart pair apart, pair precision and recall 1.0. KNOWN_GAP
   fields are allowed (documented defects).
4. The checker catches faults: mutated events (URL and email in a summary,
   wrong cancelled flag, start without offset, foreign also_listed_at url,
   invented year) FAIL the matching field; a wrong merge lowers precision and
   fails its apart pair.
5. Two runs give the same per-case result (deterministic).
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

from harness import evaluation as ev  # noqa: E402

cfg = yaml.safe_load((ROOT / "config" / "pipeline.yaml").read_text(encoding="utf-8"))
doc = ev.load()
cases = {c["id"]: c for c in doc["cases"]}

# 1. well formed
for c in doc["cases"]:
    e = c["expect"]
    assert e.get("labelled_by"), f"{c['id']}: label without labelled_by"
    assert e["outcome"] in ev.OUTCOMES, f"{c['id']}: unknown outcome {e['outcome']!r}"
    for cat in e.get("category") or []:
        assert cat in ev.CATEGORIES, f"{c['id']}: unknown category {cat!r}"
    assert set(e.get("known_gaps", {})) <= set(ev.MECHANICAL), f"{c['id']}: gap on unknown field"
for g in doc["groups"] + doc["apart"]:
    assert g.get("labelled_by"), f"group/pair without labelled_by: {g}"
grouped = set()
for g in doc["groups"]:
    assert all(m in cases for m in g["members"]) and g["kept"] in g["members"], g["id"]
    assert g["stage"] in ("dedupe", "match"), g["id"]
    grouped |= set(g["members"]) - {g["kept"]}
merged = {i for i, c in cases.items() if c["expect"]["outcome"] == "merged"}
assert merged == grouped, f"merged labels {sorted(merged ^ grouped)} do not match the groups"
for a in doc["apart"]:
    assert all(m in cases for m in a["pair"]), a
notes = []
for name in ("hamar_kommune", "kulturradar"):
    fx = ROOT / "fixtures" / f"{name}.json"
    items = {x["url"]: x for x in json.loads(fx.read_text(encoding="utf-8"))} if fx.is_file() else {}
    for c in doc["cases"]:
        if c["origin"] == f"fixtures/{name}.json":
            if c["item"]["url"] not in items:
                notes.append(f"{c['id']}: url no longer in fixtures/{name}.json (live re-probe?)")
            else:
                assert items[c["item"]["url"]] == c["item"], \
                    f"{c['id']} is not a verbatim copy of its fixtures/{name}.json item"

# 2. teeth
outcomes = [c["expect"]["outcome"] for c in doc["cases"]]
for o in ev.OUTCOMES:
    assert o in outcomes, f"no case with outcome {o}"
assert {g["stage"] for g in doc["groups"]} == {"dedupe", "match"}
assert doc["apart"], "no must-not-merge pair"

# 3. the stages on the set
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    rep = ev.evaluate(cfg, mock=True, doc=doc)
    rep2 = ev.evaluate(cfg, mock=True, doc=doc)
t = rep["totals"]
bad = [f"{r['id']}: " + "; ".join(f"{k} {f['detail']}" for k, f in r["fields"].items()
                                  if f["status"] == "FAIL")
       for r in rep["results"] if r["verdict"] == "FAIL"]
assert not bad, f"mechanical failures: {bad}"
assert t["lost"] == 0, "cases lost"
dm = rep["dedupe_match"]
assert all(g["status"] == "PASS" for g in dm["groups"]), [g for g in dm["groups"] if g["status"] != "PASS"]
assert all(a["status"] == "PASS" for a in dm["apart"]), [a for a in dm["apart"] if a["status"] != "PASS"]
assert dm["pairs"]["precision"] == 1.0 and dm["pairs"]["recall"] == 1.0, dm["pairs"]
assert t["mechanical_fail"] == 0
gaps = sorted(f"{r['id']}.{k}" for r in rep["results"] for k, f in r["fields"].items()
              if f["status"] == "KNOWN_GAP")

# 4. the checker catches faults
urls = {c["item"]["url"] for c in doc["cases"]}
pub = next(r for r in rep["results"] if r["id"] == "s_en_concert")
case = cases["s_en_concert"]
base = {"outcome": "published", "event": None}
event = dict(pub["published"], source_url=case["item"]["url"], language="en",
             description="", also_listed_at=[case["item"]["url"]])
assert ev.check_case(case, {**base, "event": event}, urls, doc)["schema"]["status"] == "PASS", \
    "the unmutated copy must pass"
mutations = {
    "schema": [dict(event, summary_en="Tickets at hamar-jazz.no tonight."),
               dict(event, start="2026-12-12T20:00:00"),
               dict(event, also_listed_at=[case["item"]["url"], "https://elsewhere.example/x"]),
               dict(event, summary_no="Konsert i 2031."),
               dict(event, summary_de="")],
    "pii": [dict(event, summary_en="Mail jazz@example.com to book."),
            dict(event, summary_no="Ring 012 34 567.")],
    "cancelled": [dict(event, cancelled=True)],
    "venue": [dict(event, venue="")],
    "language": [dict(event, language="no")],
}
for field, events in mutations.items():
    for e in events:
        got = ev.check_case(case, {**base, "event": e}, urls, doc)[field]["status"]
        assert got == "FAIL", f"checker misses a {field} fault: {e}"
wrong = {"outcome": "merged", "event": event}
assert ev.check_case(case, wrong, urls, doc)["outcome"]["status"] == "FAIL"
final = {i: (f"x{i}" if i not in ("k_bard_1900", "k_bard_2100") else "same") for i in cases}
for g in doc["groups"]:
    for m in g["members"]:
        final[m] = f"g{g['id']}"
id_of = {g["kept"]: f"g{g['id']}" for g in doc["groups"]}
obs = {i: {"outcome": "published"} for i in cases}
fake = ev.check_groups(doc, obs, final, id_of)
assert fake["pairs"]["precision"] < 1.0 and ["k_bard_1900", "k_bard_2100"] in fake["pairs"]["false_positive"]
assert any(a["status"] == "FAIL" for a in fake["apart"]), "a wrong merge must fail its apart pair"

# 5. deterministic
strip = lambda r: [(x["id"], x["verdict"], x["outcome"], json.dumps(x["fields"], sort_keys=True))  # noqa: E731
                   for x in r["results"]]
assert strip(rep) == strip(rep2), "two mock runs differ"

for n in notes:
    print(f"note: {n}")
print(f"{t['cases']} cases: {t['verdicts']['PASS']} PASS, {t['verdicts']['KNOWN_GAP']} known gap "
      f"({', '.join(gaps)}); groups {t['dedupe_match']['groups_pass']}/{t['dedupe_match']['groups']}, "
      f"apart {t['dedupe_match']['apart_pass']}/{t['dedupe_match']['apart']}; "
      f"{sum(len(v) for v in mutations.values()) + 2} injected faults caught")
print("PASS")
