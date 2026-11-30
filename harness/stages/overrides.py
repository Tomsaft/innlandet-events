"""Admin overrides as seen by one stage (dedupe or match). Pure code, no SQL.

An override row is {id, kind, a_id, b_id} (harness.db stores them):
  split   a and b are never in one cluster, also not through other members.
  merge   b is always merged into a (rule "admin_merge"), even if not similar;
          a is then also preferred over b as the kept copy.
  prefer  when a and b end up merged, a is the kept copy.
Rows whose ids are not both in this stage's input are ignored here.

approve_suspect / hold_suspect (REVIEW_KINDS) are a person's decision on one
suspected prompt injection (a_id = b_id); harness.stages.pipeline applies
them before dedupe, and this class ignores them (a == b).
"""
from harness.db import assign_ids

KINDS = ("split", "merge", "prefer")
REVIEW_KINDS = ("approve_suspect", "hold_suspect")


class Overrides:
    def __init__(self, rows=None, ids=None):
        index: dict[str, int] = {}
        for i, x in enumerate(ids or []):
            index.setdefault(x, i)
        self.split: set[frozenset] = set()
        self.merges: list[tuple] = []        # (override id, a index, b index)
        self.prefer: set[tuple] = set()      # (winner index, loser index)
        for r in rows or []:
            a, b = index.get(r["a_id"]), index.get(r["b_id"])
            if a is None or b is None or a == b:
                continue
            if r["kind"] == "split":
                self.split.add(frozenset((a, b)))
            elif r["kind"] == "merge":
                self.merges.append((r.get("id"), a, b))
                self.prefer.add((a, b))
            elif r["kind"] == "prefer":
                self.prefer.add((a, b))

    @classmethod
    def build(cls, rows, events: list[dict], ids: list[str] | None) -> "Overrides":
        if not rows:
            return cls()
        return cls(rows, ids if ids is not None else assign_ids(events))

    def apart(self, group_a, group_b) -> bool:
        """True if a split override separates any member of a from any of b."""
        if not self.split:
            return False
        return any(frozenset((x, y)) in self.split for x in group_a for y in group_b)

    def keeper(self, members: list[int], default: int) -> int:
        """Kept copy of a cluster. `members` in preference order (first = best by
        the stage's own rule). The default stays unless a prefer/merge override
        inside the cluster ranks it below another member; then the first member
        an override prefers and none ranks below wins, else the first member
        none ranks below (a cycle keeps the default)."""
        if not self.prefer:
            return default
        inside = set(members)
        pairs = [(a, b) for a, b in self.prefer if a in inside and b in inside]
        losers = {b for _, b in pairs}
        if default not in losers:
            return default
        winners = {a for a, _ in pairs} - losers
        return next((m for m in members if m in winners),
                    next((m for m in members if m not in losers), default))
