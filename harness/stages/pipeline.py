"""Dedupe + match pass on the stored enriched input, recorded in the database.

Used by run.py (`dedupe`, `match`) and by the admin API, which re-runs it
after every override change. Pure code, no LLM: no model call, so Budget
does not apply. All SQL goes through harness.db.

No event may disappear silently: every run's inputs are stored (including
upcoming items the LLM did not enrich, which are recorded as not enriched and
do not take part in dedupe/match), every drop is a 'merged' decision, and
audit() lists any input that is neither published, nor dropped via a chain of
merged decisions ending at a published event, nor recorded as not enriched.
record() raises LostEventsError (and the caller's transaction rolls back) if
that list is not empty.
"""
from datetime import datetime

from harness import db
from harness.stages.dedupe import dedupe
from harness.stages.match import match

TICKETMASTER, KULTURRADAR = "ticketmaster", "kulturradar"
FEEDS = ("main", TICKETMASTER, KULTURRADAR)
DEDUPE_STAGE = {"main": "dedupe", TICKETMASTER: "dedupe_ticketmaster",
                KULTURRADAR: "dedupe_kulturradar"}


class LostEventsError(RuntimeError):
    """An input event is neither published nor recorded as merged."""


class NoInputError(RuntimeError):
    """No enrich run in the database yet."""


def feed_of(e: dict) -> str:
    """Hamar (and any future town source) is the 'main' feed; the second and
    third sources are deduped on their own before match (as before)."""
    sid = e.get("source_id")
    return sid if sid in (TICKETMASTER, KULTURRADAR) else "main"


def store_enriched(conn, events: list[dict], meta: dict,
                   not_enriched: list[tuple[dict, str]] | None = None) -> int:
    """One 'enrich' run: every enriched event (all sources), then every
    upcoming item that was not enriched as (event, reason) with reason
    'budget' / 'failed' / 'limit' / 'suspect' (events.enrichment 'not_enriched_<reason>'),
    plus the run metadata that out/run.json holds (runs.meta). Caller commits."""
    rest = list(not_enriched or [])
    alls = list(events) + [e for e, _ in rest]
    status = [db.ENRICHED] * len(events) + [f"not_enriched_{r}" for _, r in rest]
    run_id = db.start_run(conn, "enrich", meta=meta)
    ids = db.assign_ids(alls)
    db.add_events(conn, run_id, [{"id": i, "feed": feed_of(e), "data": e, "enrichment": st}
                                 for i, e, st in zip(ids, alls, status)])
    db.finish_run(conn, run_id, len(alls), len(alls), 0)
    return run_id


def enriched_input(conn) -> tuple[dict, list[dict]]:
    """(latest enrich run that was not halted by the kill switch, its events
    [{id, feed, data}]). A halted run is never published (harness/safety.py)."""
    src = db.latest_enrich_run(conn)
    if src is None:
        raise NoInputError("No enriched events in the database: run "
                           "`python run.py enrich` (or `all --offline --mock`) first.")
    return src, db.run_events(conn, src["id"])


def _dedupe_feed(rows: list[dict], overrides, decisions: list, rep: dict):
    events, ids = [r["data"] for r in rows], [r["id"] for r in rows]
    trace = {}
    kept, report = dedupe(events, overrides, ids, trace)
    stage = DEDUPE_STAGE[rows[0]["feed"]] if rows else None
    for m in trace["merged"]:
        kept_id, dropped_id = ids[m["kept"]], ids[m["dropped"]]
        details = {"kept": events[m["kept"]]["source_url"],
                   "dropped": events[m["dropped"]]["source_url"]}
        if m["override_id"] is not None:
            details["override_id"] = m["override_id"]
        decisions.append((stage, "merged", kept_id, dropped_id, m["rule"], details))
        rep[dropped_id] = kept_id
    for i in trace["skipped"]:               # unparsable start: passed through, published
        decisions.append((stage, "skipped", None, ids[i], "unparsable_start",
                          {"source_url": events[i].get("source_url"),
                           "start": events[i].get("start")}))
    return kept, [ids[k] for k in trace["kept"]], report


def _translate(overrides, rep: dict) -> list[dict]:
    """Overrides for match, with ids moved to the copy that survived dedupe.
    A split on a and b becomes a split on their survivors, so nothing that
    dedupe put with a can be matched with b either."""
    out = []
    for o in overrides or []:
        a, b = rep.get(o["a_id"], o["a_id"]), rep.get(o["b_id"], o["b_id"])
        if a != b:
            out.append({**o, "a_id": a, "b_id": b})
    return out


class Outcome:
    """In-memory view of a computed (or stored) run: where each input ended up.

    `decisions` are tuples (stage, kind, kept_id, dropped_id, rule, details),
    `published` is [(event_id, data)], `inputs` is [{id, feed, data}].
    """

    def __init__(self, inputs: list[dict], decisions: list, published: list):
        self.data = {r["id"]: r["data"] for r in inputs}
        self.unenriched = {r["id"] for r in inputs if not db.is_enriched(r)}
        self.published = {eid for eid, _ in published}
        self.into = {d[3]: d[2] for d in decisions if d[1] == "merged"}
        self.rep = {d[3]: d[2] for d in decisions
                    if d[1] == "merged" and d[0] in DEDUPE_STAGE.values()}
        self.near = set()
        for d in decisions:
            if d[1] == "near_miss":
                self.near.add(frozenset((d[2], d[3])))
        self._final = {x: final_id(x, self.published, self.into) for x in self.data}

    def final(self, eid: str) -> str | None:
        return self._final.get(eid)

    def together(self, a: str, b: str) -> bool:
        fa = self.final(a)
        return fa is not None and fa == self.final(b)

    def cluster(self, eid: str) -> set:
        f = self.final(eid)
        return {x for x, fx in self._final.items() if fx == f}

    def kept_is(self, a: str) -> bool:
        """a (or the copy of a that survived exact dedupe) is the published one."""
        return self.final(a) in (a, self.rep.get(a))

    def is_near_pair(self, a: str, b: str) -> bool:
        return (frozenset((a, b)) in self.near or
                frozenset((self.rep.get(a, a), self.rep.get(b, b))) in self.near)

    def title(self, eid: str) -> str:
        return (self.data.get(eid) or {}).get("title") or eid


def usable_start(e: dict | None) -> bool:
    """The event's start parses as an ISO date/time."""
    try:
        datetime.fromisoformat(e["start"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


def describe(o: dict, out: Outcome) -> str:
    """'merge override #3 (Title A + Title B)'."""
    return f"{o['kind']} override #{o['id']} ({out.title(o['a_id'])} + {out.title(o['b_id'])})"


def evaluate(out: Outcome, overrides, stage: str | None = None) -> list[dict]:
    """Overrides the outcome does not honour: [{id, reason}].

    split: a and b must not end in the same published event. merge: they
    must. prefer: when together, a (or its exact-dedupe survivor) must be the
    published copy. Overrides with an id outside this run's input are stale
    or out of scope (e.g. a Ticketmaster id in the Hamar-only dedupe run) and
    are not judged here. In the Hamar-only "dedupe" stage a merge with a side
    that has no usable start is not judged either: dedupe leaves it to match.
    """
    overrides = list(overrides or [])
    conflicts = []
    for o in overrides:
        a, b = o["a_id"], o["b_id"]
        if a not in out.data or b not in out.data:
            continue
        if a in out.unenriched or b in out.unenriched:
            continue                           # not enriched: not published, not judged
        if stage == "dedupe" and o["kind"] == "merge" and not (
                usable_start(out.data[a]) and usable_start(out.data[b])):
            continue
        reason = None
        if o["kind"] == "split" and out.together(a, b):
            reason = "the pair ended up merged anyway"
        elif o["kind"] == "merge" and not out.together(a, b):
            ca, cb = out.cluster(a), out.cluster(b)
            blocker = next((x for x in overrides if x["kind"] == "split" and (
                (x["a_id"] in ca and x["b_id"] in cb) or (x["a_id"] in cb and x["b_id"] in ca))),
                None)
            if blocker is not None:
                reason = f"kept apart by {describe(blocker, out)}"
            elif not usable_start(out.data.get(a)):
                reason = "the event to keep has no usable start time"
            else:
                reason = "could not be applied"
        elif o["kind"] == "prefer" and out.together(a, b) and not out.kept_is(a):
            kept = out.final(a)
            source = (out.data.get(kept) or {}).get("source_id")
            reason = f"{out.title(kept)} ({source}) is published instead"
        if reason:
            conflicts.append({"id": o["id"], "reason": reason})
    return conflicts


def compute_dedupe(conn, overrides=None) -> dict:
    """Dedupe of the main (Hamar) feed on the latest enrich run, not stored."""
    src, inputs = enriched_input(conn)
    rows = [r for r in inputs if r["feed"] == "main"]
    decisions, rep = [], {}
    kept, kept_ids, report = _dedupe_feed([r for r in rows if db.is_enriched(r)],
                                          overrides, decisions, rep)
    return {"src": src, "inputs": rows, "decisions": decisions,
            "published": list(zip(kept_ids, kept)), "kept": kept, "report": report,
            "overrides": list(overrides or [])}


def compute(conn, overrides=None, match_cfg: dict | None = None) -> dict:
    """Full pass on the latest enrich run, not stored: exact dedupe per feed
    (Hamar, Ticketmaster, Kulturradar), then fuzzy match over all, honouring
    the admin overrides. The admin API dry-runs with this."""
    mcfg = match_cfg or {}
    src, inputs = enriched_input(conn)
    decisions, rep, events, ids, extra = [], {}, [], [], {}
    for feed in FEEDS:   # only enriched events are deduped, matched and published
        rows = [r for r in inputs if r["feed"] == feed and db.is_enriched(r)]
        kept, kept_ids, report = _dedupe_feed(rows, overrides, decisions, rep)
        events += kept
        ids += kept_ids
        if feed != "main":
            extra[feed] = report
    trace = {}
    kept, report = match(events, mcfg.get("source_priority") or [],
                         mcfg.get("venue_aliases"), _translate(overrides, rep), ids, trace)
    for name, rep_ in extra.items():
        report[f"{name}_dedupe"] = {k: rep_[k] for k in ("input", "output", "removed")}
    for m in trace["merged"]:
        decisions.append(("match", "merged", ids[m["kept"]], ids[m["dropped"]],
                          m["entry"]["rule"], m["entry"]))
    for n in trace["near"]:
        decisions.append(("match", "near_miss", ids[n["a"]], ids[n["b"]],
                          n["entry"]["reason"], n["entry"]))
    for i in trace["skipped"]:
        decisions.append(("match", "skipped", None, ids[i], "unparsable_start",
                          {"source_url": events[i].get("source_url"),
                           "start": events[i].get("start")}))
    published = [(ids[k], e) for k, e in zip(trace["kept"], kept)]
    return {"src": src, "inputs": inputs, "decisions": decisions, "published": published,
            "kept": kept, "report": report, "extra": extra,
            "overrides": list(overrides or [])}


def outcome(res: dict) -> Outcome:
    return Outcome(res["inputs"], res["decisions"], res["published"])


def record(conn, stage: str, res: dict) -> dict:
    """Store a computed run (inputs, decisions, published list), audit it, and
    note in runs.meta the overrides it applied and any it could not honour
    ("conflicts": [{id, reason}], e.g. new data put a merge pair on opposite
    sides of a split). Raises LostEventsError if an input is unaccounted for.
    Caller commits (or rolls back on the exception: db.write_transaction).
    Returns res plus run_id and conflicts."""
    conflicts = evaluate(outcome(res), res["overrides"], stage)
    meta = {"overrides": [{k: o.get(k) for k in ("id", "kind", "a_id", "b_id")}
                          for o in res["overrides"]],
            "conflicts": conflicts}
    inputs, published = res["inputs"], res["published"]
    run_id = db.start_run(conn, stage, res["src"]["id"], meta)
    db.add_events(conn, run_id, [{"id": r["id"], "feed": r["feed"], "data": r["data"],
                                  "enrichment": r.get("enrichment")} for r in inputs])
    for d in res["decisions"]:
        db.add_decision(conn, run_id, *d)
    db.add_published(conn, run_id, published)
    lost = audit(conn, run_id)
    db.finish_run(conn, run_id, len(inputs), len(published), len(lost))
    if lost:
        raise LostEventsError(f"{stage}: {len(lost)} input event(s) neither published nor "
                              "merged: " + ", ".join(f"{e['id']} {e['data'].get('title')!r}"
                                                     for e in lost[:10]))
    return {**res, "run_id": run_id, "conflicts": conflicts}


def run_dedupe(conn, overrides=None) -> dict:
    """Stage 'dedupe': exact duplicates in the main (Hamar) feed only, stored."""
    return record(conn, "dedupe", compute_dedupe(conn, overrides))


def rebuild(conn, overrides=None, match_cfg: dict | None = None,
            stage: str = "rebuild") -> dict:
    """compute() and record() as one run; returns its id, the matched list,
    the match report (the shape of out/match.json) and the conflicts."""
    return record(conn, stage, compute(conn, overrides, match_cfg))


def final_id(eid: str, published: set, into: dict) -> str | None:
    """Published event an input ended up in (itself, or via merged decisions)."""
    x, seen = eid, set()
    while x not in published and x in into and x not in seen:
        seen.add(x)
        x = into[x]
    return x if x in published else None


def survivors(conn, run_id: int) -> dict:
    """dropped id -> kept id for the per-source dedupe merges of the run: the
    same translation rebuild() applies to overrides before match."""
    return {d["dropped_id"]: d["kept_id"] for d in db.decisions(conn, run_id)
            if d["kind"] == "merged" and d["stage"] in DEDUPE_STAGE.values()}


def merged_into(conn, run_id: int) -> dict:
    """dropped id -> kept id for every 'merged' decision of the run."""
    return {d["dropped_id"]: d["kept_id"] for d in db.decisions(conn, run_id)
            if d["kind"] == "merged"}


def audit(conn, run_id: int) -> list[dict]:
    """Input events of the run that are not accounted for: every input must be
    published, dropped through a chain of 'merged' decisions that ends at a
    published event, or recorded as not enriched (events.enrichment). Must be []."""
    published = {p["event_id"] for p in db.published(conn, run_id)}
    into = merged_into(conn, run_id)
    return [e for e in db.run_events(conn, run_id)
            if db.is_enriched(e) and final_id(e["id"], published, into) is None]
