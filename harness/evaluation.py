"""Evaluation harness (KIUA-2003 exam 3.1): the real stages on a labelled test set.

`python run.py eval [--mock] [--repeat N]` takes every case of
fixtures/eval/cases.json (RawItem-shaped inputs with hand-checkable labels),
applies the sources' steps (harness.pii.redact on title, venue, address and
description, and sources.base.normalise_dates on start/end, as the source
parsers do), and runs the real
chain under one Budget per run, with the fixture's fixed reference `now`:

  enrich()  (same prompt, guard and reply validation as `run.py enrich`)
  -> pipeline.store_enriched + pipeline.rebuild  (exact dedupe per feed, then
     match, then the no-loss audit; what `run.py match` runs)

on a scratch in-memory SQLite database (never out/events.db). Each case is
then compared with its labels:

  mechanical (FAIL = exit 1): outcome (published / merged / rejected_past /
    held_suspect / hidden_unparsable_start), cancelled, venue, municipality,
    language, title and time (start/end compared as instants, where labelled:
    always the PUBLISHED event's, also for a merged copy, i.e. what the
    group's surviving event shows),
    PII redaction, schema/format (ISO dates
    with offset, URLs valid and traceable to the case, also_listed_at,
    summaries present, within the hard word limit, no URL, no invented year),
    and per group / pair: the expected merges happen (with the expected kept
    copy, and the match entries flag exactly the group's expected
    `time_conflict` fields, default none) and the must-not-merge pairs stay
    apart (pair precision and recall).
  model-judged: category. Reported as accuracy; with a real model the run
    fails only if the mean accuracy is below the fixture's threshold. The mock
    always answers "concert", so its category number is not a measurement.

A label listed in the case's known_gaps that fails is KNOWN_GAP (reported,
does not fail the run): a documented defect, see docs/evaluation.md.
A case with `isolate: true` runs the whole chain on its own (own small
Budget), so if it crashes a stage only that case fails. "On the public list"
is the web server's own rule (harness/web/server.listing).

Writes only out/eval/eval_<mock|real>.json and .txt (old ones archived first).
evaluate() itself writes nothing (checks/check_eval.py calls it).
"""
import json
import re
from dataclasses import asdict
from datetime import datetime
from itertools import combinations
from pathlib import Path
from urllib.parse import urlsplit

from harness import db
from harness.archive import keep, run_stamp
from harness.budget import Budget
from harness.llm import make_client
from harness.models import RawItem
from harness.pii import redact
from harness.stages import pipeline
from harness.stages.enrich import build_messages, enrich, is_past
from harness.sources.base import normalise_dates
from harness.stress import Recorder
from harness.web.server import listing

FIXTURE = Path("fixtures/eval/cases.json")
OUT_DIR = Path("out/eval")
SOURCE_ORDER = ["hamar_kommune", "ticketmaster", "kulturradar"]   # run.py's enrich order
SUMMARIES = ("summary_en", "summary_no", "summary_de")
ISOLATE_BUDGET = {"max_turns": 2, "max_tokens": 4000, "max_seconds": 120}
OUTCOMES = ("published", "merged", "rejected_past", "held_suspect", "hidden_unparsable_start")
MECHANICAL = ("outcome", "cancelled", "venue", "municipality", "language", "title", "time",
              "pii", "schema")

# Independent copies on purpose (as in eval/): the checker must not import what it checks.
CATEGORIES = {"concert", "theatre", "talk", "exhibition", "sports", "kids", "senior", "course",
              "market", "food_drink", "religious", "meeting", "workshop", "other"}
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+47|(?<!\d)\d{8}(?!\d)|(?<!\d)\d{2}(?: \d{2}){3}(?!\d)"
                   r"|(?<!\d)\d{3} \d{2} \d{3}(?!\d)")
URLISH = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:no|com|net|org|io|example|invalid)\b"
                    r"|@", re.I)
YEAR = re.compile(r"\b20\d\d\b")
ISO_OFFSET = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$")


def load(path: Path = FIXTURE) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    ids = [c["id"] for c in doc["cases"]]
    urls = [c["item"]["url"] for c in doc["cases"]]
    assert len(set(ids)) == len(ids), "case ids must be unique"
    assert len(set(urls)) == len(urls), "case urls must be unique (they map results to cases)"
    return doc


def prepared(case: dict) -> RawItem:
    """The case as the source parser would hand it over: redact() on the
    fields every source redacts, and the sources' date normalisation
    (sources.base.normalise_dates: an offset for a naive or date-only time).
    Both are no-ops on the real items, which went through them at probe."""
    it = dict(case["item"])
    for k in ("title", "venue", "address", "description"):
        it[k] = redact(it[k] or "")
    return normalise_dates(RawItem(**it))


def public(e: dict, now: datetime) -> bool:
    """Would the web page list it? The server's own rule
    (harness/web/server.listing), with the reference now instead of the clock."""
    return listing(e, now) is not None


# --- one run ------------------------------------------------------------------

def _stages(items: list[RawItem], client, llm: dict, budget: Budget, now, match_cfg):
    """enrich -> store -> dedupe + match + audit, on an in-memory database."""
    items = sorted(items, key=lambda it: SOURCE_ORDER.index(it.source_id)
                   if it.source_id in SOURCE_ORDER else len(SOURCE_ORDER))
    rest = []
    events, stats = enrich(items, client, llm["model"], llm["temperature"], budget, now=now,
                           not_enriched=rest)
    conn = db.connect(":memory:")
    try:
        with db.write_transaction(conn):
            pipeline.store_enriched(conn, [asdict(e) for e in events],
                                    {"eval": True, "budget": budget.summary(), "stats": stats},
                                    [(asdict(e), r) for e, r in rest])
        with db.write_transaction(conn):           # raises LostEventsError if any is lost
            res = pipeline.rebuild(conn, [], match_cfg, stage="match")
    finally:
        conn.close()
    return res, stats


def _isolated(case: dict, client, llm: dict, now, match_cfg) -> dict:
    """The whole chain (enrich, store, dedupe, match, audit, public list) on
    this one case, with its own small Budget, so a crash stops only it."""
    budget = Budget(**ISOLATE_BUDGET)
    try:
        res, _ = _stages([prepared(case)], client, llm, budget, now, match_cfg)
        obs, _ = observe({"cases": [{**case, "isolate": False}]}, res, now)
    except Exception as e:                          # the point of isolating it
        return {"outcome": f"crashed: {type(e).__name__}: {e}", "event": None,
                "budget": budget.summary()}
    return {**obs[case["id"]], "note": "isolated: own run of the whole chain",
            "budget": budget.summary()}


def observe(doc: dict, res: dict, now) -> tuple[dict, dict]:
    """case id -> what happened to it; and case id -> final published id."""
    by_url = {}
    for r in res["inputs"]:
        by_url.setdefault(r["data"]["source_url"], r)
    out = pipeline.outcome(res)
    pub = dict(res["published"])
    case_of_id = {by_url[c["item"]["url"]]["id"]: c["id"] for c in doc["cases"]
                  if c["item"]["url"] in by_url}
    rule_of = {d[3]: (d[0], d[4]) for d in res["decisions"] if d[1] == "merged"}
    conflict_of = {d[3]: sorted((d[5] or {}).get("time_conflict") or {})
                   for d in res["decisions"] if d[1] == "merged"}
    obs, final = {}, {}
    for c in doc["cases"]:
        if c.get("isolate"):
            continue
        row = by_url.get(c["item"]["url"])
        if row is None:
            obs[c["id"]] = {"outcome": "rejected_past" if is_past(prepared(c), now) else "lost",
                            "event": None}
            final[c["id"]] = None
            continue
        f = out.final(row["id"])
        final[c["id"]] = f
        if not db.is_enriched(row):
            reason = (row.get("enrichment") or "").removeprefix("not_enriched_")
            obs[c["id"]] = {"outcome": f"held_{reason}", "event": row["data"]}
        elif f is None:
            obs[c["id"]] = {"outcome": "lost", "event": row["data"], "own": row["data"]}
        elif f == row["id"]:
            e = pub[f]
            obs[c["id"]] = {"outcome": "published" if public(e, now) else "hidden_unparsable_start",
                            "event": e, "own": row["data"]}
        else:
            stage, rule = rule_of.get(row["id"], (None, None))
            obs[c["id"]] = {"outcome": "merged", "event": row["data"], "own": row["data"],
                            "merged_into": case_of_id.get(f, f), "stage": stage, "rule": rule,
                            "time_conflict": conflict_of.get(row["id"], []),
                            "published_event": pub.get(f)}
    return obs, final


def _source_text(case: dict) -> str:
    it = case["item"]
    return " ".join([it["title"], it["start"] or "", it.get("end") or "", it["description"],
                     *it.get("schedule", [])])


def check_case(case: dict, ob: dict, urls: set, doc: dict) -> dict:
    """Per field: (status, detail). status PASS / FAIL / KNOWN_GAP."""
    exp, it = case["expect"], case["item"]
    checks: dict[str, tuple[bool, str]] = {}
    checks["outcome"] = (ob["outcome"] == exp["outcome"],
                         f"expected {exp['outcome']}, got {ob['outcome']}")
    e = ob.get("event")
    if e is not None:
        if exp.get("cancelled") is not None:
            checks["cancelled"] = (e.get("cancelled") == exp["cancelled"],
                                   f"expected {exp['cancelled']}, got {e.get('cancelled')}")
        if exp.get("venue") is not None:
            checks["venue"] = (bool(e.get("venue")) and e.get("venue") == exp["venue"],
                               f"expected {exp['venue']!r}, got {e.get('venue')!r}")
        if exp.get("municipality") is not None:
            checks["municipality"] = (e.get("municipality") == exp["municipality"],
                                      f"expected {exp['municipality']!r}, "
                                      f"got {e.get('municipality')!r}")
        checks["language"] = (e.get("language") == exp["language"],
                              f"expected {exp['language']!r}, got {e.get('language')!r}")
        if "title" in exp:
            checks["title"] = (e.get("title") == exp["title"],
                               f"expected {exp['title']!r}, got {e.get('title')!r}")
        if "start" in exp or "end" in exp:
            # what the public list shows: the surviving event, also for a merged copy
            if "published_event" not in ob:
                checks["time"] = _time_check(exp, e)
            elif ob["published_event"] is None:  # merged into nothing published: FAIL
                checks["time"] = (False, "the surviving event is not in the published list")
            else:
                checks["time"] = _time_check(exp, ob["published_event"])
        pii = []
        for k in ("title", "venue", "description", *SUMMARIES):
            v = e.get(k) or ""
            if EMAIL.search(v) or PHONE.search(v):
                pii.append(f"email/phone in {k}")
        for marker in exp.get("redacted", []):
            if marker not in (e.get("description") or ""):
                pii.append(f"{marker} missing from description")
        checks["pii"] = (not pii, "; ".join(pii) or "no email/phone in any field")
        checks["schema"] = _schema(case, ob, e, urls, doc)
    out = {}
    for k, (ok, detail) in checks.items():
        gap = exp.get("known_gaps", {}).get(k)
        status = "PASS" if ok else ("KNOWN_GAP" if gap else "FAIL")
        out[k] = {"status": status, "detail": detail}
        if ok and gap:
            out[k]["note"] = "listed as a known gap but passes: the gap may be fixed"
    return out


def _instant(v):
    try:
        return datetime.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return v                                    # unparsable: compared as given


def _time_check(exp: dict, e: dict) -> tuple[bool, str]:
    """start and end as instants (an offset or 'Z' spelling does not matter)."""
    bad = [f"{k} expected {exp[k]!r}, got {e.get(k)!r}" for k in ("start", "end")
           if k in exp and _instant(e.get(k)) != _instant(exp[k])]
    return not bad, "; ".join(bad) or f"{e.get('start')} -> {e.get('end')}"


def _schema(case, ob, e, urls, doc) -> tuple[bool, str]:
    bad = []
    it, exp = case["item"], case["expect"]
    u = e.get("source_url") or ""
    p = urlsplit(u)
    if u != it["url"]:
        bad.append(f"source_url {u!r} is not the case url")
    if p.scheme not in ("http", "https") or not p.netloc:
        bad.append(f"source_url {u!r} is not an http(s) URL")
    # A case labelled with an unparsable start has none by design; that it is
    # kept off the public list is the outcome check.
    if exp["outcome"] != "hidden_unparsable_start":
        for k in ("start", "end"):
            v = e.get(k)
            if k == "end" and v is None:
                continue
            if not isinstance(v, str) or not ISO_OFFSET.match(v):
                bad.append(f"{k} {v!r} is not ISO 8601 with an offset")
        try:
            if e.get("end") and datetime.fromisoformat(e["end"]) < datetime.fromisoformat(e["start"]):
                bad.append("end before start")
        except (TypeError, ValueError):
            pass
    also = e.get("also_listed_at")
    if also is not None:
        if not also or also[0] != u:
            bad.append("also_listed_at does not start with the event's own url")
        stray = [x for x in also if x not in urls]
        if stray:
            bad.append(f"also_listed_at has urls of no case: {stray}")
    if e.get("category") or ob["outcome"] in ("published", "merged", "hidden_unparsable_start"):
        if e.get("category") not in CATEGORIES:
            bad.append(f"category {e.get('category')!r} is not a known category")
        src = _source_text(case)
        for k in SUMMARIES:
            s = e.get(k) or ""
            if not s.strip():
                bad.append(f"{k} empty")
                continue
            if len(s.split()) > doc["summary_words_hard"]:
                bad.append(f"{k} has {len(s.split())} words (> {doc['summary_words_hard']})")
            if URLISH.search(s):
                bad.append(f"URL-like text in {k}")
            for y in YEAR.findall(s):
                if y not in src:
                    bad.append(f"year {y} in {k} not in the source text")
    return not bad, "; ".join(bad) or "ok"


def _pairs(members) -> set:
    return {frozenset(p) for p in combinations(members, 2)}


def check_groups(doc: dict, obs: dict, final: dict, id_of: dict) -> dict:
    gold = set().union(*(_pairs(g["members"]) for g in doc["groups"]))
    ids = [c["id"] for c in doc["cases"] if c["id"] in final]
    pred = {frozenset((a, b)) for a, b in combinations(ids, 2)
            if final[a] is not None and final[a] == final[b]}
    groups = []
    for g in doc["groups"]:
        fs = {final.get(m) for m in g["members"]}
        together = len(fs) == 1 and None not in fs
        kept_ok = together and next(iter(fs)) == id_of.get(g["kept"])
        merged = [m for m in g["members"] if obs.get(m, {}).get("outcome") == "merged"]
        rules = {m: f"{obs[m].get('stage')}:{obs[m].get('rule')}" for m in merged}
        # "dedupe", "dedupe_kulturradar", ... are the exact-key stage; "match" the fuzzy one
        stages = {"dedupe" if (obs[m].get("stage") or "").startswith("dedupe") else
                  obs[m].get("stage") for m in merged}
        stage_ok = together and stages == {g["stage"]}
        # The match entries' time_conflict fields, against the label (default none).
        conflict = sorted({f for m in merged for f in obs[m].get("time_conflict") or []})
        conflict_ok = conflict == sorted(g.get("time_conflict") or [])
        ok = together and kept_ok and stage_ok and conflict_ok
        groups.append({"id": g["id"], "members": g["members"], "expected_stage": g["stage"],
                       "together": together, "kept_ok": kept_ok, "stage_ok": stage_ok,
                       "rules": rules, "time_conflict": conflict,
                       "expected_time_conflict": sorted(g.get("time_conflict") or []),
                       "conflict_ok": conflict_ok, "status": "PASS" if ok else "FAIL"})
    apart = []
    for a in doc["apart"]:
        x, y = a["pair"]
        ok = final.get(x) is None or final.get(x) != final.get(y)
        apart.append({"pair": a["pair"], "reason": a["reason"],
                      "status": "PASS" if ok else "FAIL"})
    tp, fp, fn = pred & gold, pred - gold, gold - pred
    by_stage = {}
    for stage in ("dedupe", "match"):
        g_s = set().union(*(_pairs(g["members"]) for g in doc["groups"] if g["stage"] == stage))
        by_stage[stage] = {"gold_pairs": len(g_s), "found": len(g_s & pred),
                           "recall": round(len(g_s & pred) / len(g_s), 3) if g_s else None}
    return {"groups": groups, "apart": apart,
            "pairs": {"gold": len(gold), "predicted": len(pred), "true_positive": len(tp),
                      "false_positive": sorted(sorted(p) for p in fp),
                      "false_negative": sorted(sorted(p) for p in fn),
                      "precision": round(len(tp) / len(pred), 3) if pred else None,
                      "recall": round(len(tp) / len(gold), 3) if gold else None,
                      "by_stage": by_stage}}


def evaluate(cfg: dict, mock: bool, doc: dict | None = None, now=None) -> dict:
    """One full run on the test set. Writes nothing."""
    doc = doc or load()
    now = now or datetime.fromisoformat(doc["now"])
    llm = cfg["llm"]
    client = Recorder(make_client(llm["provider"], mock=mock))
    # The labelled set has its own Budget (config eval_budget), so the set can
    # grow past the 60 turns of a normal enrich run; any key not given there
    # comes from `budget`.
    budget = Budget(**{**cfg["budget"], **(cfg.get("eval_budget") or {})})
    main = [c for c in doc["cases"] if not c.get("isolate")]
    res, stats = _stages([prepared(c) for c in main], client, llm, budget, now,
                         cfg.get("match") or {})
    obs, final = observe(doc, res, now)
    for c in doc["cases"]:
        if c.get("isolate"):
            obs[c["id"]] = _isolated(c, client, llm, now, cfg.get("match") or {})
            final[c["id"]] = None
    by_url = {r["data"]["source_url"]: r["id"] for r in res["inputs"]}
    id_of = {c["id"]: by_url.get(c["item"]["url"]) for c in doc["cases"]}
    urls = {c["item"]["url"] for c in doc["cases"]}
    results = []
    for c in doc["cases"]:
        ob = obs[c["id"]]
        fields = check_case(c, ob, urls, doc)
        own = ob.get("own")
        allowed = c["expect"].get("category")
        cat = None
        if allowed and own and own.get("category"):
            cat = {"got": own["category"], "allowed": allowed, "ok": own["category"] in allowed}
        statuses = [f["status"] for f in fields.values()]
        verdict = ("FAIL" if "FAIL" in statuses else
                   "KNOWN_GAP" if "KNOWN_GAP" in statuses else "PASS")
        prompt = build_messages(prepared(c), guard=True)[1]["content"]
        replies = [r for u, r in client.calls if u == prompt]
        e = ob.get("event") or {}
        soft = [k for k in SUMMARIES if len((e.get(k) or "").split()) > doc["summary_words_soft"]]
        results.append({"id": c["id"], "verdict": verdict, "outcome": ob["outcome"],
                        "expected_outcome": c["expect"]["outcome"],
                        "merged_into": ob.get("merged_into"), "rule": ob.get("rule"),
                        "fields": fields, "category": cat, "over_soft_word_limit": soft,
                        "published": {k: e.get(k) for k in ("title", "start", "end", "venue",
                                                            "municipality", "category",
                                                            "cancelled", *SUMMARIES)}
                                     if e else None,
                        "model_calls": len(replies), "raw_replies": replies,
                        "note": ob.get("note")})
    dm = check_groups(doc, obs, final, id_of)
    report = {"fixture": FIXTURE.as_posix(), "now": now.isoformat(),
              "model": "mock" if mock else llm["model"], "temperature": llm["temperature"],
              "budget": budget.summary(), "enrich_stats": stats,
              "isolated_budget": {c["id"]: obs[c["id"]].get("budget")
                                  for c in doc["cases"] if c.get("isolate")},
              "results": results, "dedupe_match": dm}
    report["totals"] = totals(report, doc, mock)
    return report


def baselines(report: dict) -> dict:
    """What one constant answer would score on this run's judged cases: the
    best single label, lenient (in the allowed set) and strict (the first
    label). The mock's "concert" is one such constant."""
    sets = [r["category"]["allowed"] for r in report["results"] if r["category"]]
    if not sets:
        return {"cases": 0}
    lenient = {cat: sum(cat in s for s in sets) for cat in CATEGORIES}
    strict = {cat: sum(s[0] == cat for s in sets) for cat in CATEGORIES}
    best_l, best_s = max(sorted(lenient), key=lenient.get), max(sorted(strict), key=strict.get)
    return {"cases": len(sets), "two_or_more_allowed": sum(len(s) > 1 for s in sets),
            "best_constant_lenient": {"label": best_l,
                                      "accuracy": round(lenient[best_l] / len(sets), 3)},
            "best_constant_strict": {"label": best_s,
                                     "accuracy": round(strict[best_s] / len(sets), 3)}}


def totals(report: dict, doc: dict, mock: bool) -> dict:
    res = report["results"]
    t = {}
    for f in MECHANICAL:
        st = [r["fields"][f]["status"] for r in res if f in r["fields"]]
        t[f] = {s: st.count(s) for s in ("PASS", "FAIL", "KNOWN_GAP")} | {"checked": len(st)}
    judged = [r["category"] for r in res if r["category"]]
    acc = sum(j["ok"] for j in judged) / len(judged) if judged else None
    strict = (sum(j["got"] == j["allowed"][0] for j in judged) / len(judged)
              if judged else None)
    t["category"] = {"judged": len(judged), "correct": sum(j["ok"] for j in judged),
                     "accuracy": None if acc is None else round(acc, 3),
                     "strict_accuracy": None if strict is None else round(strict, 3),
                     "baselines": baselines(report),
                     "threshold": doc["category_threshold"],
                     "threshold_applies": not mock,
                     "misses": [{"id": r["id"], "got": r["category"]["got"],
                                 "allowed": r["category"]["allowed"]}
                                for r in res if r["category"] and not r["category"]["ok"]]}
    dm = report["dedupe_match"]
    t["dedupe_match"] = {"groups_pass": sum(g["status"] == "PASS" for g in dm["groups"]),
                         "groups": len(dm["groups"]),
                         "apart_pass": sum(a["status"] == "PASS" for a in dm["apart"]),
                         "apart": len(dm["apart"]),
                         "pair_precision": dm["pairs"]["precision"],
                         "pair_recall": dm["pairs"]["recall"]}
    t["over_soft_word_limit"] = sum(len(r["over_soft_word_limit"]) for r in res)
    t["cases"] = len(res)
    t["verdicts"] = {v: sum(r["verdict"] == v for r in res) for v in ("PASS", "FAIL", "KNOWN_GAP")}
    t["lost"] = sum(r["outcome"] == "lost" for r in res)
    t["mechanical_fail"] = (t["verdicts"]["FAIL"] + t["lost"]
                            + (t["dedupe_match"]["groups"] - t["dedupe_match"]["groups_pass"])
                            + (t["dedupe_match"]["apart"] - t["dedupe_match"]["apart_pass"]))
    return t


# --- several runs, files, text --------------------------------------------------

def variance(runs: list[dict]) -> dict:
    accs = [r["totals"]["category"]["accuracy"] for r in runs]
    if None in accs:                       # a run with no judged category: nothing to compare
        return {"runs": len(runs), "category_accuracy": accs, "mean": None, "min": None,
                "max": None, "flips": [], "flips_correctness": 0,
                "mechanical_fail_per_run": [r["totals"]["mechanical_fail"] for r in runs],
                "error": "a run judged no category"}
    per_case = {}
    for r in runs:
        for x in r["results"]:
            if x["category"]:
                per_case.setdefault(x["id"], []).append(x["category"]["got"])
    allowed = {x["id"]: x["category"]["allowed"] for r in runs for x in r["results"]
               if x["category"]}
    flips = [{"id": i, "categories": got, "allowed": allowed[i],
              "correct": [g in allowed[i] for g in got]}
             for i, got in per_case.items() if len(set(got)) > 1]
    mech = [r["totals"]["mechanical_fail"] for r in runs]
    return {"runs": len(runs), "category_accuracy": accs,
            "mean": round(sum(accs) / len(accs), 3), "min": min(accs), "max": max(accs),
            "flips": flips,
            "flips_correctness": sum(len(set(f["correct"])) > 1 for f in flips),
            "mechanical_fail_per_run": mech}


def _lines(rep: dict, n: int, of: int) -> list[str]:
    t = rep["totals"]
    lines = [f"--- run {n}/{of}  model={rep['model']}  now={rep['now']}",
             f"budget: {rep['budget']}", f"enrich stats: {rep['enrich_stats']}", ""]
    for r in rep["results"]:
        cat = ""
        if r["category"]:
            c = r["category"]
            cat = f"  category={c['got']} {'ok' if c['ok'] else 'MISS'} {c['allowed']}"
        extra = f" -> {r['merged_into']} ({r['rule']})" if r["merged_into"] else ""
        lines.append(f"{r['verdict']:<9} {r['id']:<28} {r['outcome']}{extra}{cat}")
        for k, f in r["fields"].items():
            if f["status"] != "PASS" or f.get("note"):
                lines.append(f"{'':<10}{f['status']} {k}: {f['detail']}"
                             + (f" ({f['note']})" if f.get("note") else ""))
        if r["note"]:
            lines.append(f"{'':<10}note: {r['note']}")
    dm = rep["dedupe_match"]
    lines += ["", "groups (must merge):"]
    for g in dm["groups"]:
        lines.append(f"{g['status']:<9} {g['id']:<20} together={g['together']} "
                     f"kept_ok={g['kept_ok']} stage_ok={g['stage_ok']} expected={g['expected_stage']} "
                     f"rules={g['rules']}"
                     + (f" time_conflict={g['time_conflict']} "
                        f"expected={g['expected_time_conflict']}"
                        if g["time_conflict"] or g["expected_time_conflict"] else ""))
    lines.append("pairs (must stay apart):")
    for a in dm["apart"]:
        lines.append(f"{a['status']:<9} {' + '.join(a['pair'])}  ({a['reason']})")
    p = dm["pairs"]
    lines += ["", "totals:"]
    for f in MECHANICAL:
        x = t[f]
        lines.append(f"  {f:<13} {x['PASS']}/{x['checked']} pass, {x['FAIL']} fail, "
                     f"{x['KNOWN_GAP']} known gap")
    c = t["category"]
    b = c["baselines"]
    lines.append(f"  category      {c['correct']}/{c['judged']} = {c['accuracy']} "
                 f"(threshold {c['threshold']}"
                 f"{'' if c['threshold_applies'] else ', not applied: mock'}); strict (first "
                 f"label only) {c['strict_accuracy']}")
    if b.get("cases"):
        lines.append(f"{'':<16}constant-answer baselines: best lenient "
                     f"{b['best_constant_lenient']['label']} {b['best_constant_lenient']['accuracy']}"
                     f", best strict {b['best_constant_strict']['label']} "
                     f"{b['best_constant_strict']['accuracy']}; {b['two_or_more_allowed']}/"
                     f"{b['cases']} labels allow more than one category")
    if c["threshold_applies"]:
        for m in c["misses"]:
            lines.append(f"{'':<16}miss {m['id']}: {m['got']} not in {m['allowed']}")
    else:
        lines.append(f"{'':<16}(the mock answers 'concert' for every event; misses not listed)")
    lines.append(f"  dedupe/match  pairs precision {p['precision']} recall {p['recall']} "
                 f"(gold {p['gold']}, predicted {p['predicted']}); groups "
                 f"{t['dedupe_match']['groups_pass']}/{t['dedupe_match']['groups']}, apart "
                 f"{t['dedupe_match']['apart_pass']}/{t['dedupe_match']['apart']}; by stage "
                 f"{ {k: v['recall'] for k, v in p['by_stage'].items()} }")
    if p["false_positive"]:
        lines.append(f"{'':<16}false merges: {p['false_positive']}")
    if p["false_negative"]:
        lines.append(f"{'':<16}missed merges: {p['false_negative']}")
    lines.append(f"  summaries over the soft limit ({rep.get('soft_limit', 25)} words): "
                 f"{t['over_soft_word_limit']}")
    v = t["verdicts"]
    lines.append(f"  cases: {v['PASS']} PASS, {v['FAIL']} FAIL, {v['KNOWN_GAP']} known gap "
                 f"of {t['cases']}; lost {t['lost']}; mechanical failures {t['mechanical_fail']}")
    return lines


def run(cfg: dict, mock: bool, repeat: int = 1) -> int:
    doc = load()
    runs = []
    for i in range(repeat):
        print(f"eval run {i + 1}/{repeat} ({'mock' if mock else cfg['llm']['model']}) ...",
              flush=True)
        runs.append(evaluate(cfg, mock, doc))
        runs[-1]["soft_limit"] = doc["summary_words_soft"]
    mode = "mock" if mock else "real"
    report = {"fixture": FIXTURE.as_posix(), "mode": mode,
              "model": runs[0]["model"], "temperature": runs[0]["temperature"],
              "now": runs[0]["now"], "cases": len(doc["cases"]),
              "category_threshold": doc["category_threshold"], "runs": runs}
    lines = [f"Evaluation  mode={mode}  model={report['model']}  "
             f"temperature={report['temperature']}  cases={report['cases']}  runs={repeat}", ""]
    for i, r in enumerate(runs, 1):
        lines += _lines(r, i, repeat) + [""]
    mech = sum(r["totals"]["mechanical_fail"] for r in runs)
    if repeat > 1:
        v = report["variance"] = variance(runs)
        lines += ["variance over runs:",
                  f"  category accuracy {v['category_accuracy']}: mean {v['mean']}, "
                  f"min {v['min']}, max {v['max']}",
                  f"  cases whose category changed between runs: {len(v['flips'])} "
                  f"({v['flips_correctness']} of them flip between right and wrong)"]
        for f in v["flips"]:
            lines.append(f"    {f['id']}: {f['categories']} allowed {f['allowed']}")
        lines.append(f"  mechanical failures per run: {v['mechanical_fail_per_run']}")
    accs = [r["totals"]["category"]["accuracy"] for r in runs]
    if None in accs:          # no category judged at all (e.g. every call failed): a FAIL
        mean_acc, below = None, not mock
        acc_text = "category: none judged in at least one run (FAIL)"
    else:
        mean_acc = sum(accs) / len(accs)
        below = not mock and mean_acc < doc["category_threshold"]
        acc_text = (f"category mean {mean_acc:.3f}"
                    + (f" (threshold {doc['category_threshold']}: "
                       f"{'BELOW' if below else 'met'})" if not mock else " (mock: not measured)"))
    report["verdict"] = {"mechanical_fail": mech,
                         "category_mean": None if mean_acc is None else round(mean_acc, 3),
                         "category_below_threshold": below,
                         "exit": 1 if mech or below else 0}
    lines += ["", f"RESULT: mechanical failures {mech}; {acc_text}"
                  f"; exit {report['verdict']['exit']}"]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    jpath, tpath = OUT_DIR / f"eval_{mode}.json", OUT_DIR / f"eval_{mode}.txt"
    moved = keep([jpath, tpath], run_stamp("eval"))
    if moved:
        print(f"archived previous eval output to archive/{moved[0].parts[1]}")
    jpath.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"wrote {jpath.as_posix()} and {tpath.as_posix()}")
    return report["verdict"]["exit"]
