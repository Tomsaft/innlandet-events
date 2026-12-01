"""Rescore stored eval runs against the reviewed labels (no model call).

The one-off script that wrote docs/eval/eval_rescore_group_review_2026-12-01.{json,txt},
kept as the record of how they were made. Run from the repo root with
`PYTHONPATH=. python docs/eval/rescore_group_review_2026-12-01.py`. It needs the
local archive copy of the fixture from before the review (archive/ is not in git)
and refuses to overwrite its output files.
"""
import json
from pathlib import Path
from harness import evaluation

new = {c["id"]: c["expect"].get("category") for c in evaluation.load()["cases"]}
old_doc = json.loads(Path("archive/2026-12-01_122831_eval-label-review/fixtures/eval/cases.json")
                     .read_text(encoding="utf-8"))
old = {c["id"]: c["expect"].get("category") for c in old_doc["cases"]}
changed = sorted(i for i in new if new[i] != old.get(i))

def score(results, labels):
    judged = [(r["id"], r["category"]["got"], labels[r["id"]]) for r in results if r["category"]]
    ok = sum(g in a for _, g, a in judged)
    st = sum(g == a[0] for _, g, a in judged)
    n = len(judged)
    rep = {"results": [{"category": {"allowed": a}} for _, _, a in judged]}
    return {"judged": n, "lenient": f"{ok}/{n} = {round(ok / n, 3)}",
            "strict": f"{st}/{n} = {round(st / n, 3)}",
            "baselines": evaluation.baselines(rep)}

sources = [("docs/eval/eval_real_x3_fixed.json", "real qwen2.5:3b v2"),
           ("docs/eval/eval_real_x3.json", "real qwen2.5:3b v1 (before the repairs)"),
           ("docs/eval/eval_mock_dupes_time_qa_after.json", "mock v3"),
           ("docs/eval/eval_mock_fixed3.json", "mock v2")]
out = {"about": "Rescoring of stored eval runs against the group review of 2026-12-01 "
                "(fixtures/eval/cases.json; before = archive/2026-12-01_122831_eval-label-review/"
                "fixtures/eval/cases.json). Only the stored category answers are rescored; no model "
                "was called. Labels changed: " + ", ".join(f"{i} {old[i]} -> {new[i]}" for i in changed),
       "changed_labels": {i: {"before": old[i], "after": new[i]} for i in changed}, "runs": []}
lines = [out["about"], ""]
for path, name in sources:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    for k, run in enumerate(doc["runs"], 1):
        res = run["results"]
        b, a = score(res, old), score(res, new)
        got = {r["id"]: r["category"]["got"] for r in res if r["category"] and r["id"] in changed}
        out["runs"].append({"file": path, "label": name, "run": k, "answers_on_changed": got,
                            "before": b, "after": a})
        lines.append(f"{path} ({name}) run {k}: answers on changed labels {got}")
        for tag, s in (("before", b), ("after ", a)):
            bl = s["baselines"]
            lines.append(f"  {tag} lenient {s['lenient']}, strict {s['strict']}; best constant "
                         f"lenient {bl['best_constant_lenient']['label']} "
                         f"{bl['best_constant_lenient']['accuracy']}, strict "
                         f"{bl['best_constant_strict']['label']} {bl['best_constant_strict']['accuracy']}; "
                         f"{bl['two_or_more_allowed']}/{bl['cases']} allow more than one")
# cross-check run 1 from the raw replies themselves
raw = json.loads(Path("docs/eval/eval_real_run1_raw_fixed.json").read_text(encoding="utf-8"))["run"]
for r in raw["results"]:
    if r["id"] in changed:
        cats = [json.loads(x).get("category") for x in r.get("raw_replies") or []]
        lines.append(f"docs/eval/eval_real_run1_raw_fixed.json run 1 raw reply category for {r['id']}: "
                     f"{cats} (stored got {r['category']['got']})")
        out["run1_raw_reply_categories"] = {r["id"]: cats}
base = Path("docs/eval/eval_rescore_group_review_2026-12-01")
for ext in (".json", ".txt"):
    assert not base.with_suffix(ext).exists(), "would overwrite"
base.with_suffix(".json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
base.with_suffix(".txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
