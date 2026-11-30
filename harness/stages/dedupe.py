import sys
from datetime import datetime, timezone

from harness.stages.match import to_aware
from harness.stages.overrides import Overrides


def _norm(s: str | None) -> str:
    return " ".join((s or "").casefold().split())


def event_key(e: dict) -> tuple:
    """Same event = same normalised title, start instant (UTC) and venue."""
    # A start without an offset is Oslo wall time (as in match), not the
    # machine's local time.
    start = to_aware(datetime.fromisoformat(e["start"])).astimezone(timezone.utc)
    return (_norm(e["title"]), start, _norm(e["venue"]))


def _key_or_none(e: dict) -> tuple | None:
    """event_key, or None when the start is missing or unparsable."""
    try:
        datetime.fromisoformat(e["start"])
    except (KeyError, TypeError, ValueError):
        return None
    return event_key(e)


def dedupe(events: list[dict], overrides=None, ids: list[str] | None = None,
           trace: dict | None = None) -> tuple[list[dict], dict]:
    """Drop later events whose key was already seen; keep order otherwise.

    Done in code, not by the LLM: no model call, so no Budget needed.

    Optional admin `overrides` (rows {id, kind, a_id, b_id}, see
    harness/stages/overrides.py) refer to event ids: `ids` (parallel to
    `events`; default harness.db.assign_ids). split pairs never share a
    cluster, merge pairs are merged (rule "admin_merge"), prefer picks the kept
    copy. Without overrides the result is exactly the plain exact-key dedupe.

    An event whose start is missing or unparsable is never dropped or merged
    here: it passes through unchanged, is listed in report["skipped"] (only
    when there is one) and gets a one-line warning on stderr. Admin merges
    involving it are left to match (which can merge it in as the dropped copy).

    `trace`, if given, is filled with indices into `events`: "kept" (one per
    output event), "merged" ([{kept, dropped, rule, override_id}]) and
    "skipped" ([index]), so the caller can store every decision with full ids.
    """
    ov = Overrides.build(overrides, events, ids)
    keys = [_key_or_none(e) for e in events]
    skipped = [i for i, k in enumerate(keys) if k is None]
    for i in skipped:
        print(f"dedupe: unparsable start {events[i].get('start')!r}, passed through: "
              f"{events[i].get('source_url')}", file=sys.stderr)
    clusters: list[list[int]] = []
    cluster_of: dict[int, int] = {}
    by_key: dict[tuple, list[int]] = {}
    for i, k in enumerate(keys):
        if k is None:                        # own cluster, never joined by key
            cluster_of[i] = len(clusters)
            clusters.append([i])
            continue
        target = next((c for c in by_key.get(k, []) if not ov.apart(clusters[c], [i])), None)
        if target is None:
            target = len(clusters)
            clusters.append([])
            by_key.setdefault(k, []).append(target)
        clusters[target].append(i)
        cluster_of[i] = target

    via: dict[int, int | None] = {}          # index -> admin merge override id
    for oid, a, b in ov.merges:              # in override order
        if keys[a] is None or keys[b] is None:
            continue                         # unparsable start: left to match
        ca, cb = cluster_of[a], cluster_of[b]
        if ca == cb or ov.apart(clusters[ca], clusters[cb]):
            continue                         # already together, or a split forbids it
        for x in clusters[cb]:
            cluster_of[x] = ca
            via[x] = oid
        for x in clusters[ca]:               # the keeper may come from b's side
            via.setdefault(x, oid)
        clusters[ca].extend(clusters[cb])
        clusters[cb] = []

    keeper_of: dict[int, int] = {}
    kept_idx = []
    for members in sorted((sorted(c) for c in clusters if c), key=lambda m: m[0]):
        k = ov.keeper(members, members[0])
        kept_idx.append(k)
        for m in members:
            keeper_of[m] = k

    merged, traced = [], []
    for i, e in enumerate(events):
        k = keeper_of[i]
        if k == i:
            continue
        entry = {"kept": events[k]["source_url"], "dropped": e["source_url"]}
        rule = "exact_key" if keys[i] == keys[k] else "admin_merge"
        if rule != "exact_key":
            entry["rule"] = rule             # optional extra field, admin merges only
        merged.append(entry)
        traced.append({"kept": k, "dropped": i, "rule": rule,
                       "override_id": via.get(i) if rule == "admin_merge" else None})
    kept = [events[k] for k in kept_idx]
    if trace is not None:
        trace["kept"] = kept_idx
        trace["merged"] = traced
        trace["skipped"] = skipped
    report = {"input": len(events), "output": len(kept),
              "removed": len(events) - len(kept), "merged": merged}
    if skipped:                              # optional field, only when non-empty
        report["skipped"] = [events[i].get("source_url") for i in skipped]
    return kept, report
