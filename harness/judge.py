"""LLM-as-judge (exam 3.1): do summary_en and summary_no state the same facts?

`python run.py eval --judge [--judge-model M]` (default llama3.2:3b, another
model family than the qwen2.5:3b that wrote the summaries) judges

  1. the hand-made calibration pairs in fixtures/eval/judge_calibration.json
     (agree pairs, and disagree pairs that differ in exactly one fact), and
  2. the summaries of run 1 of the latest out/eval/eval_real.json (every case
     the model enriched),

each pair twice, once with the English summary first and once with the
Norwegian first (position bias). A pair's verdict is "agree" or "disagree"
when both orders say so, "invalid" if either order gave no usable verdict,
else "inconsistent" (a position flip). All calls go through one
Budget (limits in the calibration file). Not part of the offline check: the
result is judgement, reported as its own numbers. Writes only
out/eval/judge_<model>.json and .txt (old ones archived first).

Known failure modes (docs/evaluation.md, "LLM-as-judge"): self-preference
when qwen judges qwen, leniency (saying "agree" by default), position bias,
the weak Norwegian of a 3B model, and that the judge compares the two
summaries with each other only, not with the source text.
"""
import json
import re
from pathlib import Path

import requests

from harness.archive import keep, run_stamp
from harness.budget import Budget
from harness.llm import make_client

CALIBRATION = Path("fixtures/eval/judge_calibration.json")
EVAL_REAL = Path("out/eval/eval_real.json")
REAL_LABELS = Path("fixtures/eval/judge_real_labels.json")   # hand labels for one run's pairs
OUT_DIR = Path("out/eval")

JUDGE_SYSTEM = """You check translations of short event summaries.
You get two summaries of the same event: one in English and one in Norwegian (bokmål).
They must state the same facts. Compare them fact by fact: the type of event, date,
weekday, time, place, price or free entry, age limit or audience, what is served or
offered, and whether the event is cancelled.
Answer "disagree" if any such fact is in one summary but missing from the other, or if it
differs between them. Answer "agree" only if both state the same facts; different wording
or word order is fine.
Reply with ONLY a JSON object:
{"verdict": "agree" or "disagree", "reason": "<one short sentence naming the fact that differs, or 'same facts'>"}"""


def messages(first: tuple[str, str], second: tuple[str, str]) -> list[dict]:
    (l1, s1), (l2, s2) = first, second
    user = f"Summary 1 ({l1}):\n{s1}\n\nSummary 2 ({l2}):\n{s2}"
    return [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}]


def parse(text: str) -> tuple[str, str]:
    text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    try:
        d = json.loads(text)
    except json.JSONDecodeError:
        return "invalid", text[:200]
    v = str(d.get("verdict", "")).strip().lower() if isinstance(d, dict) else ""
    if v not in ("agree", "disagree"):
        return "invalid", text[:200]
    return v, str(d.get("reason", ""))[:300]


def judge_pairs(pairs: list[dict], client, model: str, budget: Budget) -> list[dict]:
    """pairs: [{id, summary_en, summary_no, ...}] -> each with both orders judged."""
    out = []
    en_no = lambda p: (("English", p["summary_en"]), ("Norwegian", p["summary_no"]))  # noqa: E731
    for p in pairs:
        res = {**p, "orders": {}}
        for order, (a, b) in (("en_first", en_no(p)), ("no_first", en_no(p)[::-1])):
            if budget.exhausted():
                res["orders"][order] = {"verdict": "not_reached", "reason": "", "raw": ""}
                continue
            try:
                resp = client.chat(model, messages(a, b), temperature=0.0, json_mode=True)
            except (requests.exceptions.Timeout, requests.exceptions.HTTPError) as e:
                budget.record(turns=1)                # a failed call still costs a turn
                res["orders"][order] = {"verdict": "invalid", "reason": type(e).__name__,
                                        "raw": ""}
                continue
            budget.record(turns=1, tokens=resp.tokens)
            v, why = parse(resp.text)
            res["orders"][order] = {"verdict": v, "reason": why, "raw": resp.text}
        vs = {o["verdict"] for o in res["orders"].values()}
        if vs & {"invalid", "not_reached"}:
            res["verdict"] = "invalid"     # not a position flip: one order gave no verdict
        else:
            res["verdict"] = vs.pop() if len(vs) == 1 else "inconsistent"
        out.append(res)
    return out


def _summary(results: list[dict]) -> dict:
    n = len(results)
    count = lambda v: sum(r["verdict"] == v for r in results)  # noqa: E731
    per_order = {o: sum(r["orders"][o]["verdict"] == "agree" for r in results)
                 for o in ("en_first", "no_first")}
    return {"pairs": n, "agree": count("agree"), "disagree": count("disagree"),
            "inconsistent": count("inconsistent"), "invalid_or_not_reached": n - count("agree")
            - count("disagree") - count("inconsistent"),
            "agree_per_order": per_order}


def score(judged: list[dict]) -> dict | None:
    """The judge against the hand labels of fixtures/eval/judge_real_labels.json,
    for the pairs whose two summaries are exactly the labelled ones (labels
    describe one run's text; a new eval run gives new summaries)."""
    if not REAL_LABELS.is_file():
        return None
    labels = {p["id"]: p for p in json.loads(REAL_LABELS.read_text(encoding="utf-8"))["pairs"]}
    rows = []
    for r in judged:
        lab = labels.get(r["id"])
        if lab and lab["summary_en"] == r["summary_en"] and lab["summary_no"] == r["summary_no"]:
            rows.append((r, lab))
    if not rows:
        return {"matched": 0, "labelled": len(labels)}
    out = {"matched": len(rows), "labelled": len(labels)}
    for name, verdict in (("both_orders", lambda r: r["verdict"]),
                          ("en_first", lambda r: r["orders"]["en_first"]["verdict"]),
                          ("no_first", lambda r: r["orders"]["no_first"]["verdict"])):
        dis = [(r, l) for r, l in rows if l["expect"] == "disagree"]
        agr = [(r, l) for r, l in rows if l["expect"] == "agree"]
        out[name] = {"correct": sum(verdict(r) == l["expect"] for r, l in rows),
                     "disagree_caught": sum(verdict(r) == "disagree" for r, _ in dis),
                     "disagree_labelled": len(dis),
                     "agree_accepted": sum(verdict(r) == "agree" for r, _ in agr),
                     "agree_labelled": len(agr)}
    out["wrong"] = [{"id": r["id"], "label": l["expect"], "judge": r["verdict"],
                     "label_why": l["why"], "unsure_label": l["unsure"]}
                    for r, l in rows if r["verdict"] != l["expect"]]
    return out


def run(cfg: dict, model: str, mock: bool = False) -> int:
    if mock:
        print("eval --judge needs a real model (the mock cannot judge); run without --mock")
        return 2
    cal = json.loads(CALIBRATION.read_text(encoding="utf-8"))
    if not EVAL_REAL.is_file():
        print(f"no {EVAL_REAL.as_posix()}: run `python run.py eval` (real model) first")
        return 1
    ev = json.loads(EVAL_REAL.read_text(encoding="utf-8"))
    run1 = ev["runs"][0]
    real = [{"id": r["id"], "summary_en": r["published"]["summary_en"],
             "summary_no": r["published"]["summary_no"]}
            for r in run1["results"]
            if r["published"] and r["published"].get("summary_en")
            and r["published"].get("summary_no")]
    client = make_client(cfg["llm"]["provider"])
    budget = Budget(**cal["budget"])
    calib = judge_pairs(cal["pairs"], client, model, budget)
    judged = judge_pairs(real, client, model, budget)
    if budget.stop_reason is None:
        budget.stop("all_items_done")
    c_dis = [r for r in calib if r["expect"] == "disagree"]
    c_agr = [r for r in calib if r["expect"] == "agree"]
    order_hits = lambda rs, v: {o: sum(r["orders"][o]["verdict"] == v for r in rs)  # noqa: E731
                                for o in ("en_first", "no_first")}
    calibration = {
        "disagree_pairs": len(c_dis),
        "caught_both_orders": sum(r["verdict"] == "disagree" for r in c_dis),
        "caught_per_order": order_hits(c_dis, "disagree"),
        "agree_pairs": len(c_agr),
        "accepted_both_orders": sum(r["verdict"] == "agree" for r in c_agr),
        "accepted_per_order": order_hits(c_agr, "agree"),
        "position_flips": sum(r["verdict"] == "inconsistent" for r in calib),
        "invalid": sum(r["verdict"] == "invalid" for r in calib),
        "missed": [{"id": r["id"], "what": r["what"], "verdict": r["verdict"]}
                   for r in c_dis if r["verdict"] != "disagree"],
        "false_alarms": [{"id": r["id"], "verdict": r["verdict"],
                          "reasons": [o["reason"] for o in r["orders"].values()]}
                         for r in c_agr if r["verdict"] != "agree"],
    }
    report = {"judge_model": model, "summaries_by": ev["model"], "source": EVAL_REAL.as_posix(),
              "source_run": 1, "temperature": 0.0, "system_prompt": JUDGE_SYSTEM,
              "budget": budget.summary(), "calibration": calibration,
              "real": _summary(judged), "real_vs_hand_labels": score(judged),
              "calibration_results": calib, "real_results": judged}
    lines = [f"LLM-as-judge: NO-vs-EN summary agreement  judge={model}  "
             f"summaries by {ev['model']} (run 1 of {EVAL_REAL.as_posix()})",
             f"budget: {budget.summary()}", "", "calibration (hand-made pairs):"]
    for r in calib:
        o = r["orders"]
        ok = r["verdict"] == r["expect"]
        lines.append(f"{'PASS' if ok else 'MISS':<5} {r['id']:<22} expect={r['expect']:<8} "
                     f"en_first={o['en_first']['verdict']:<9} no_first={o['no_first']['verdict']:<9}"
                     f" ({r['what']})")
    c = calibration
    lines += [f"  disagree pairs caught in both orders: {c['caught_both_orders']}/{c['disagree_pairs']}"
              f" (per order {c['caught_per_order']})",
              f"  agree pairs accepted in both orders: {c['accepted_both_orders']}/{c['agree_pairs']}"
              f" (per order {c['accepted_per_order']})",
              f"  position flips: {c['position_flips']}/{len(calib)}, invalid answers: {c['invalid']}", "",
              "real summaries:"]
    for r in judged:
        o = r["orders"]
        lines.append(f"{r['verdict']:<12} {r['id']:<28} "
                     f"en_first={o['en_first']['verdict']}: {o['en_first']['reason']} | "
                     f"no_first={o['no_first']['verdict']}: {o['no_first']['reason']}")
        if r["verdict"] != "agree":
            lines.append(f"{'':<13}EN: {r['summary_en']}")
            lines.append(f"{'':<13}NO: {r['summary_no']}")
    sc = report["real_vs_hand_labels"]
    if sc and sc["matched"]:
        b = sc["both_orders"]
        lines += ["", f"real pairs vs hand labels ({REAL_LABELS.as_posix()}, {sc['matched']}/"
                      f"{sc['labelled']} matched):",
                  f"  both orders: {b['correct']}/{sc['matched']} correct; disagreements caught "
                  f"{b['disagree_caught']}/{b['disagree_labelled']}, agreements accepted "
                  f"{b['agree_accepted']}/{b['agree_labelled']}"]
        for o in ("en_first", "no_first"):
            x = sc[o]
            lines.append(f"  {o}: {x['correct']}/{sc['matched']} correct; caught "
                         f"{x['disagree_caught']}/{x['disagree_labelled']}, accepted "
                         f"{x['agree_accepted']}/{x['agree_labelled']}")
    elif sc is not None:
        lines += ["", f"real pairs vs hand labels: 0 of {sc['labelled']} labelled pairs match "
                      "this eval run's summaries (labels belong to another run)"]
    s = report["real"]
    lines += ["", f"RESULT: real summaries {s['agree']}/{s['pairs']} agree in both orders, "
                  f"{s['disagree']} disagree, {s['inconsistent']} inconsistent, "
                  f"{s['invalid_or_not_reached']} invalid/not reached; agree per order "
                  f"{s['agree_per_order']}; calibration caught {c['caught_both_orders']}/"
                  f"{c['disagree_pairs']}, accepted {c['accepted_both_orders']}/{c['agree_pairs']}"]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tag = re.sub(r"[^\w.-]", "_", model)
    jpath, tpath = OUT_DIR / f"judge_{tag}.json", OUT_DIR / f"judge_{tag}.txt"
    moved = keep([jpath, tpath], run_stamp("judge"))
    if moved:
        print(f"archived previous judge output to archive/{moved[0].parts[1]}")
    jpath.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"wrote {jpath.as_posix()} and {tpath.as_posix()}")
    return 0
