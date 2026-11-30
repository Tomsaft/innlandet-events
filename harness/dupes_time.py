"""Measure: same event, two sources, different time information (demo feedback).

`python -m harness.dupes_time --label baseline` runs the real chain (exact
dedupe per feed, match, no-loss audit: harness.stages.pipeline.rebuild) on
the committed fixtures (fixtures/hamar_kommune.json, fixtures/kulturradar.json)
in an in-memory SQLite database (never out/events.db), with fixed placeholder
summaries instead of an LLM (match never reads summaries or categories), and
the eval set's reference now. No model call, so Budget does not apply.

It then lists every Hamar/Kulturradar pair that is plausibly the same event
(the match stage's own title rule, or >= 1 shared significant title token,
starts at most one Oslo day apart), classifies how their time information
differs, and records whether the pipeline merged them and what start/end the
published event shows. Match near misses are included as they are.

Writes docs/eval/dupes_time_<label>.json and .txt; an existing file of that
name is archived first (harness.archive.keep), never overwritten.
"""
import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import yaml

from harness import db
from harness.archive import keep, run_stamp
from harness.models import RawItem
from harness.sources.base import normalise_dates
from harness.stages import pipeline
from harness.stages.enrich import _event, is_past
from harness.stages.match import _Info, _significant, _titles, oslo_local

FIXTURES = ("fixtures/hamar_kommune.json", "fixtures/kulturradar.json")
NOW = "2026-11-30T12:00:00+01:00"          # fixtures/eval/cases.json "now" (probe day)
OUT = Path("docs/eval")
REPLY = {"category": "other", "summary_en": "x", "summary_no": "x", "summary_de": "x"}


def _items() -> list[RawItem]:
    out = []
    for f in FIXTURES:
        out += [normalise_dates(RawItem(**d))
                for d in json.loads(Path(f).read_text(encoding="utf-8"))]
    return out


def variant(a: _Info, b: _Info) -> list[str]:
    """How the time information of a and b differs (can be several)."""
    ea, eb = a.e.get("end"), b.e.get("end")
    out = []
    if a.known != b.known:
        out.append("date_only_vs_timed")
    if a.start == b.start and a.e["start"] != b.e["start"]:
        out.append("same_instant_other_format")
    minutes = abs((a.start - b.start).total_seconds()) / 60
    if a.known and b.known and a.day == b.day and 0 < minutes:
        out.append("doors_vs_show" if 30 <= minutes <= 90 else f"start_{int(minutes)}_min_apart")
    if a.day != b.day:
        out.append("different_day")

    def last_day(i: _Info, end):
        try:
            return oslo_local(datetime.fromisoformat(end)).date() if end else i.day
        except ValueError:
            return i.day
    if (last_day(a, ea) > a.day) != (last_day(b, eb) > b.day):
        out.append("multi_day_vs_single_day")
    if bool(ea) != bool(eb):
        out.append("start_only_vs_start_end")
    elif ea and eb and datetime.fromisoformat(ea) != datetime.fromisoformat(eb):
        out.append("different_ends")
    return out or ["same_time_info"]


def measure(cfg: dict) -> dict:
    now = datetime.fromisoformat(NOW)
    items = [it for it in _items() if not is_past(it, now)]
    events = [asdict(_event(it, REPLY)) for it in items]
    conn = db.connect(":memory:")
    try:
        with db.write_transaction(conn):
            pipeline.store_enriched(conn, events, {"dupes_time": True})
        with db.write_transaction(conn):
            res = pipeline.rebuild(conn, [], cfg.get("match") or {}, stage="match")
    finally:
        conn.close()
    out = pipeline.outcome(res)
    pub = dict(res["published"])
    id_of = {r["data"]["source_url"]: r["id"] for r in res["inputs"]}
    entry = {(d[2], d[3]): d[5] for d in res["decisions"] if d[1] == "merged"}
    near = {frozenset((d[2], d[3])): d[5] for d in res["decisions"] if d[1] == "near_miss"}

    infos = [_Info(e) for e in events]
    ham = [i for i in infos if i.source == "hamar_kommune"]
    kr = [i for i in infos if i.source == "kulturradar"]
    pairs = []
    for a in ham:
        for b in kr:
            if abs((a.day - b.day).days) > 1:
                continue
            t = _titles(a, b)
            shared = _significant(a.tokens & b.tokens)
            if not (t["base"] or t["cross"] or shared):
                continue
            ia, ib = id_of[a.e["source_url"]], id_of[b.e["source_url"]]
            together = out.together(ia, ib)
            f = out.final(ia) if together else None
            m = entry.get((ia, ib)) or entry.get((ib, ia)) or {}
            nm = near.get(frozenset((ia, ib)))
            pairs.append({
                "hamar": {k: a.e.get(k) for k in ("title", "start", "end", "venue", "source_url")},
                "kulturradar": {k: b.e.get(k) for k in ("title", "start", "end", "venue",
                                                        "source_url")},
                "title_rule": t["base"] or t["cross"], "shared_significant": shared,
                "variant": variant(a, b), "merged": together,
                "rule": m.get("rule"), "time_conflict": m.get("time_conflict"),
                "near_miss": nm.get("reason") if nm else None,
                "published": ({k: pub[f].get(k) for k in ("start", "end", "source_url")}
                              if f else None)})
    pairs.sort(key=lambda p: (not p["merged"], p["hamar"]["start"]))
    rep = res["report"]
    return {"about": __doc__.split("\n\n")[0], "fixtures": list(FIXTURES), "now": NOW,
            "inputs": len(events), "published": len(res["published"]),
            "merged_by_rule": rep.get("merged_by_rule"),
            "near_misses": rep.get("near_misses"), "candidate_pairs": pairs,
            "summary": {"candidate_pairs": len(pairs),
                        "merged": sum(p["merged"] for p in pairs),
                        "by_variant": _by_variant(pairs)}}


def _by_variant(pairs) -> dict:
    out = {}
    for p in pairs:
        for v in p["variant"]:
            s = out.setdefault(v, {"pairs": 0, "merged": 0})
            s["pairs"] += 1
            s["merged"] += p["merged"]
    return dict(sorted(out.items()))


def lines(r: dict) -> list[str]:
    s = r["summary"]
    out = [f"Duplicates with differing times, real fixtures  now={r['now']}",
           f"inputs {r['inputs']} upcoming, published {r['published']}, "
           f"merged by rule {r['merged_by_rule']}",
           f"candidate Hamar/Kulturradar pairs: {s['candidate_pairs']}, merged {s['merged']}",
           "by variant (pairs / merged):"]
    out += [f"  {k:<28} {v['pairs']} / {v['merged']}" for k, v in s["by_variant"].items()]
    out.append("")
    for p in r["candidate_pairs"]:
        h, k = p["hamar"], p["kulturradar"]
        status = f"MERGED ({p['rule'] or 'dedupe'})" if p["merged"] else "apart"
        if p["near_miss"]:
            status += f" near_miss={p['near_miss']}"
        out.append(f"{status}  variant={','.join(p['variant'])}  title_rule={p['title_rule']}")
        out.append(f"   H {h['start']} -> {h['end']}  {h['title']!r} @ {h['venue']!r}")
        out.append(f"   K {k['start']} -> {k['end']}  {k['title']!r} @ {k['venue']!r}")
        if p["published"]:
            out.append(f"   published {p['published']['start']} -> {p['published']['end']}"
                       + (f"  time_conflict={p['time_conflict']}" if p["time_conflict"] else ""))
    out += ["", f"match near misses: {len(r['near_misses'])}"]
    for n in r["near_misses"]:
        out.append(f"  {n['reason']:<22} {n['a_title']!r} / {n['b_title']!r} "
                   f"minutes_apart={n['scores']['minutes_apart']}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    args = ap.parse_args(argv)
    cfg = yaml.safe_load(Path("config/pipeline.yaml").read_text(encoding="utf-8"))
    r = measure(cfg)
    jp, tp = OUT / f"dupes_time_{args.label}.json", OUT / f"dupes_time_{args.label}.txt"
    keep([jp, tp], run_stamp("dupes_time"))
    OUT.mkdir(parents=True, exist_ok=True)
    jp.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    text = "\n".join(lines(r)) + "\n"
    tp.write_text(text, encoding="utf-8")
    print(text)
    print(f"wrote {jp.as_posix()} and {tp.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
