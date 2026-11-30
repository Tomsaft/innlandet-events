"""Admin API: review and correct dedupe/match decisions (`/api/admin/*`).

Demo / proof of concept: one user from config/web.yaml (admin:), sessions in
memory (lost on restart), 8 h expiry, cookie `admin_session` (HttpOnly,
SameSite=Strict, Path=/). Credentials are compared with hmac.compare_digest.
Every call except login and me needs a valid session (401 otherwise).

Writes (only here, never from the public pages or MCP): overrides, the admin
log, and the dedupe+match re-run each override change triggers. The re-run
uses the latest stored enriched input and makes no model call, so Budget does
not apply. Before writing, the database is copied into archive/ (CLAUDE.md).
Reads use a read-only connection (no DDL, no write lock). The password is
never logged. Event descriptions are never returned.
"""
import hmac
import secrets
import sys
import threading
import time
import traceback
from collections import deque

from harness import db
from harness.archive import run_stamp
from harness.stages import pipeline
from harness.stages.overrides import KINDS

COOKIE = "admin_session"
SESSION_SECONDS = 8 * 3600
MAX_BODY = 64 * 1024
MAX_NOTE = 500
DECISION_KINDS = ("merged", "near_miss", "skipped")
E_DEFAULTS = {"title": "", "start": None, "end": None, "venue": "", "municipality": "",
              "category": "", "cancelled": False, "source_id": "", "source_url": ""}
DB_BUSY = "database busy, try again"
NOT_ENRICHED_REASONS = ("budget", "failed", "limit", "suspect")


def not_enriched_reason(row: dict) -> str | None:
    """'budget' / 'failed' / 'limit' / 'suspect' for an events row the LLM did not enrich."""
    if db.is_enriched(row):
        return None
    return row["enrichment"].removeprefix("not_enriched_")
MAX_FAILED_LOGINS = 10          # per minute (all clients together), then 429


class AdminError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def public_event(eid: str | None, e: dict | None) -> dict | None:
    """Event object E of the admin API: no description, summaries or tags."""
    if eid is None or e is None:
        return None
    return {"id": eid, **{k: d if e.get(k) is None else e[k] for k, d in E_DEFAULTS.items()}}


def _matches(q: str, *events) -> bool:
    """Case-insensitive search in title, venue, source_url and source_id."""
    return any(q in " ".join(str(e.get(k) or "") for k in
                             ("title", "venue", "source_url", "source_id")).casefold()
               for e in events if e)


def error_response(exc: Exception) -> tuple[int, dict]:
    """503 for database errors (e.g. locked), else 500; the traceback goes to
    stderr, never into the response."""
    if isinstance(exc, db.DatabaseError):
        print(f"admin: database error: {exc}", file=sys.stderr)
        return 503, {"error": DB_BUSY}
    traceback.print_exception(exc, file=sys.stderr)
    return 500, {"error": f"internal error ({type(exc).__name__})"}


class Admin:
    def __init__(self, cfg: dict | None, match_cfg: dict | None = None, db_path=None):
        cfg = cfg or {}
        self.username = str(cfg.get("username") or "")
        self.password = str(cfg.get("password") or "")
        self.match_cfg = match_cfg or {}
        self.db_path = db_path
        # Set by server.serve: () -> breaker state per outside endpoint.
        self.dependencies = None
        self._sessions: dict[str, float] = {}       # token -> expiry (time.time())
        self._lock = threading.Lock()
        self._write = threading.Lock()              # one override change at a time
        self._fails: deque[float] = deque()          # failed login times, last minute
        self._fail_pending = 0                       # failures not yet in admin_log
        self._fail_logged = 0.0                      # last login_failed row written

    # --- sessions -------------------------------------------------------------

    def cookie(self, token: str | None) -> str:
        if token is None:
            return f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_SECONDS}"

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            t = time.time()
            for k in [k for k, exp in self._sessions.items() if exp <= t]:
                del self._sessions[k]
            return token in self._sessions

    def _login(self, body: dict) -> str:
        if not self.username or not self.password:
            raise AdminError(503, "admin login is not configured (config/web.yaml admin:)")
        self.flush_failed_logins()
        with self._lock:
            t = time.time()
            while self._fails and self._fails[0] <= t - 60:
                self._fails.popleft()
            if len(self._fails) >= MAX_FAILED_LOGINS:
                raise AdminError(429, "too many attempts, wait a minute")
        user, pw = body.get("username"), body.get("password")
        ok_user = ok_pw = False
        if isinstance(user, str) and isinstance(pw, str):
            ok_user = hmac.compare_digest(user.encode("utf-8"), self.username.encode("utf-8"))
            ok_pw = hmac.compare_digest(pw.encode("utf-8"), self.password.encode("utf-8"))
        if not (ok_user and ok_pw):
            self._failed_login()
            raise AdminError(401, "wrong username or password")
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[token] = time.time() + SESSION_SECONDS
        self._log("login", {"username": self.username})
        return token

    def _failed_login(self):
        """Count it. admin_log gets at most one login_failed row per minute,
        holding the count of failures since the previous row."""
        with self._lock:
            self._fails.append(time.time())
            self._fail_pending += 1
        self.flush_failed_logins()

    def flush_failed_logins(self, force: bool = False):
        """Write pending failures if a minute has passed since the last row
        (or force, e.g. at server shutdown). Called on every login attempt, so
        a count is not lost when no later failure comes."""
        with self._lock:
            t = time.time()
            if not self._fail_pending or (not force and t - self._fail_logged < 60):
                return
            count, self._fail_pending, self._fail_logged = self._fail_pending, 0, t
        try:
            self._log("login_failed", {"count": count})
        except Exception:
            with self._lock:                # e.g. database locked: keep the count
                self._fail_pending += count
                self._fail_logged = 0.0     # retry at the next opportunity
            raise

    # --- dispatch -------------------------------------------------------------

    def handle(self, method: str, parts: list[str], query: dict, body: dict | None,
               token: str | None) -> tuple[int, dict, str | None]:
        """(status, JSON body, Set-Cookie value or None) for /api/admin/<parts>.
        Always answers: database errors give 503, anything unexpected 500."""
        try:
            return self._route(method, parts, query, body, token)
        except AdminError as e:
            return e.status, {"error": e.message}, None
        except pipeline.NoInputError as e:
            return 409, {"error": str(e)}, None
        except pipeline.LostEventsError as e:
            return 500, {"error": f"audit failed, nothing was saved: {e}"}, None
        except Exception as e:
            status, data = error_response(e)
            return status, data, None

    def _route(self, method, parts, query, body, token):
        if parts == ["login"] and method == "POST":
            return 200, {"ok": True}, self.cookie(self._login(body or {}))
        if parts == ["me"] and method == "GET":
            return 200, {"logged_in": self.valid(token)}, None
        if not self.valid(token):
            raise AdminError(401, "login required")
        if parts == ["logout"] and method == "POST":
            with self._lock:
                self._sessions.pop(token, None)
            self._log("logout", {})
            return 200, {"ok": True}, self.cookie(None)
        if method == "GET" and len(parts) == 1:
            route = {"summary": self.summary, "decisions": self.decisions,
                     "events": self.events, "overrides": self.overrides,
                     "log": self.log}.get(parts[0])
            if route:
                return 200, route(query), None
        if parts == ["overrides"] and method == "POST":
            return 201, self.create_override(body or {}), None
        if len(parts) == 2 and parts[0] == "overrides" and method == "DELETE":
            return 200, self.revoke_override(parts[1]), None
        raise AdminError(404, "not found")

    # --- connections ----------------------------------------------------------

    def _conn(self):
        """Read-write (creates the schema if needed). Only for writes."""
        return db.connect(self.db_path)

    def _read(self):
        """Read-only: no PRAGMA journal_mode, no DDL, no write lock. Falls back
        to a read-write connect only once, when the database does not exist."""
        try:
            return db.connect(self.db_path, readonly=True)
        except db.NoData:
            return self._conn()

    # --- reads ----------------------------------------------------------------

    def _summary(self, conn) -> dict:
        run = db.latest_published_run(conn)
        active = db.overrides(conn, active_only=True)
        counts = {"input": 0, "published": 0, "merged": 0, "near_miss": 0, "skipped": 0,
                  "overrides_active": len(active), "overrides_conflict": 0, "lost": 0,
                  "not_enriched": 0,
                  "not_enriched_by_reason": {r: 0 for r in NOT_ENRICHED_REASONS}}
        if run is None:
            return {"run": None, "counts": counts, "halt": self._halt(conn)}
        conflicts = self._conflicts(run)
        counts["overrides_conflict"] = sum(1 for o in active if o["id"] in conflicts)
        decs = db.decisions(conn, run["id"])
        for d in decs:
            counts[d["kind"]] = counts.get(d["kind"], 0) + 1
        # An unparsable start is skipped by dedupe and by match: count the event once.
        counts["skipped"] = len({d["dropped_id"] for d in decs if d["kind"] == "skipped"})
        counts.update(input=run["input"] or 0, published=run["output"] or 0,
                      lost=len(pipeline.audit(conn, run["id"])))
        for r in db.run_events(conn, run["id"]):
            reason = not_enriched_reason(r)
            if reason:
                counts["not_enriched"] += 1
                by = counts["not_enriched_by_reason"]
                by[reason] = by.get(reason, 0) + 1
        return {"run": {"id": run["id"], "stage": run["stage"], "started_at": run["started_at"]},
                "counts": counts, "halt": self._halt(conn)}

    @staticmethod
    def _halt(conn) -> dict | None:
        """The kill switch state (harness/safety.py): set when the newest
        enrich run was halted (its inputs are stored but not published, the
        run above stays live), else None."""
        newest = (db.enrich_runs(conn, 1) or [None])[0]
        if not db.is_halted(newest):
            return None
        h = newest["meta"]["halt"]
        return {"run_id": newest["id"], "started_at": newest["started_at"],
                "reasons": [{k: t.get(k) for k in ("condition", "bound", "source", "value",
                                                   "threshold", "why")}
                            for t in h.get("reasons") or []],
                "consecutive": h.get("consecutive"), "abandoned": bool(h.get("abandoned")),
                "abandon_error": h.get("abandon_error")}

    def _with_dependencies(self, summary: dict) -> dict:
        """Add the breaker state (read-only, in memory, no DB) when serve() set it."""
        if self.dependencies:
            summary["dependencies"] = self.dependencies()
        return summary

    def summary(self, query=None) -> dict:
        conn = self._read()
        try:
            return self._with_dependencies(self._summary(conn))
        finally:
            conn.close()

    @staticmethod
    def _conflicts(run: dict | None) -> dict:
        """override id -> reason, for overrides the run could not honour."""
        meta = (run or {}).get("meta") or {}
        return {c["id"]: c["reason"] for c in meta.get("conflicts") or []}

    def _latest(self, conn):
        run = db.latest_published_run(conn)
        if run is None:
            return None, {}
        return run, {r["id"]: r["data"] for r in db.run_events(conn, run["id"])}

    def decisions(self, query: dict) -> dict:
        kind = query.get("kind", "all")
        if kind not in DECISION_KINDS + ("all",):
            raise AdminError(400, "kind must be merged, near_miss, skipped or all")
        q = (query.get("q") or "").strip().casefold()
        conn = self._read()
        try:
            run, inputs = self._latest(conn)
            if run is None:
                return {"items": []}
            active = db.overrides(conn, active_only=True)
            by_id = {o["id"]: o for o in active}
            # Index each override by its own pair AND by the pair of dedupe
            # survivors (what match compared), so a split on (a, b) where dedupe
            # merged b into c is found on the match near miss (a, c) too.
            rep = pipeline.survivors(conn, run["id"])
            own: dict[frozenset, list] = {}       # overrides on exactly this pair
            via: dict[frozenset, list] = {}       # ... on it through dedupe survivors
            for o in active:                      # oldest first
                p_own = frozenset((o["a_id"], o["b_id"]))
                p_via = frozenset((rep.get(o["a_id"], o["a_id"]), rep.get(o["b_id"], o["b_id"])))
                own.setdefault(p_own, []).append(o)
                if p_via != p_own:
                    via.setdefault(p_via, []).append(o)

            def for_pair(a, b, first=None):
                """The override for a card: `first` (named by the decision), else
                one on exactly this pair, else the newest that applies through
                dedupe survivors; `others` lists the ids of any further ones."""
                p = frozenset((a, b))
                cands = own.get(p, []) + via.get(p, [])
                if first is None and cands:
                    first = own[p][-1] if own.get(p) else cands[-1]
                if first is None:
                    return None
                item = {"id": first["id"], "kind": first["kind"]}
                rest = [o["id"] for o in cands if o["id"] != first["id"]]
                if rest:
                    item["others"] = rest
                return item

            decs = db.decisions(conn, run["id"])
            # An admin merge that folded an event in (also a derived pair such as
            # (A, X) after merge(A, B) when X was merged with B) names its override.
            admin_merge = {d["dropped_id"]: by_id.get((d["details"] or {}).get("override_id"))
                           for d in decs if d["kind"] == "merged" and d["rule"] == "admin_merge"}
            # One Skipped item per event: an unparsable start is skipped by dedupe
            # and by match; the first item lists every stage in details.stages.
            skip_stages: dict[str, list] = {}
            for d in decs:
                if d["kind"] == "skipped":
                    skip_stages.setdefault(d["dropped_id"], []).append(d["stage"])
            shown_skips = set()
            items = []
            for d in decs:
                if kind != "all" and d["kind"] != kind:
                    continue
                details = d["details"]
                if d["kind"] == "skipped":
                    if d["dropped_id"] in shown_skips:
                        continue
                    shown_skips.add(d["dropped_id"])
                    details = {**(details or {}), "stages": skip_stages[d["dropped_id"]]}
                kept = public_event(d["kept_id"], inputs.get(d["kept_id"]))
                dropped = public_event(d["dropped_id"], inputs.get(d["dropped_id"]))
                if q and not _matches(q, kept, dropped):
                    continue
                if d["kind"] == "skipped":
                    o = admin_merge.get(d["dropped_id"])   # only the merge that folded it in
                    o = {"id": o["id"], "kind": o["kind"]} if o else None
                else:
                    named = None
                    if d["kind"] == "merged" and d["rule"] == "admin_merge":
                        named = by_id.get((d["details"] or {}).get("override_id"))
                    o = for_pair(d["kept_id"], d["dropped_id"], named)
                items.append({"id": d["id"], "stage": d["stage"], "kind": d["kind"],
                              "rule": d["rule"], "details": details, "kept": kept,
                              "dropped": dropped, "override": o})
            return {"items": items}
        finally:
            conn.close()

    def events(self, query: dict) -> dict:
        q = (query.get("q") or "").strip().casefold()
        conn = self._read()
        try:
            run = db.latest_published_run(conn)
            if run is None:
                return {"items": []}
            published = {p["event_id"] for p in db.published(conn, run["id"])}
            into = pipeline.merged_into(conn, run["id"])
            skipped = {d["dropped_id"] for d in db.decisions(conn, run["id"])
                       if d["kind"] == "skipped"}
            items = []
            for row in db.run_events(conn, run["id"]):
                eid, e = row["id"], row["data"]
                if q and not _matches(q, e):
                    continue
                reason, target = not_enriched_reason(row), None
                if reason:
                    status = "not_enriched"          # stored, not published (no summaries)
                elif eid in published:
                    status = "skipped" if eid in skipped else "published"
                else:
                    target = pipeline.final_id(eid, published, into)
                    status = "merged" if target else "lost"   # "lost" cannot pass the audit
                items.append({**public_event(eid, e), "status": status, "merged_into": target,
                              "reason": reason})
            return {"items": items}
        finally:
            conn.close()

    def _current_input(self, conn) -> dict:
        """id -> event of the latest enrich run (what a re-run would use)."""
        src = db.latest_enrich_run(conn)
        return {} if src is None else {r["id"]: r["data"] for r in db.run_events(conn, src["id"])}

    def _current_unenriched(self, conn) -> set:
        """Ids of the latest enrich run that the LLM did not enrich."""
        src = db.latest_enrich_run(conn)
        return set() if src is None else {r["id"] for r in db.run_events(conn, src["id"])
                                          if not db.is_enriched(r)}

    @staticmethod
    def _override_item(o: dict, current: dict, conflicts: dict,
                       unenriched: set | None = None) -> dict:
        """a / b are null when the id is not in the latest enriched input
        (the event changed its link or start, or is gone); stale says so.
        conflict: why the latest run could not honour it (active ones only).
        inactive_reason: set when an active override is not applied at all
        because one of its events was not enriched in the latest run."""
        a, b = current.get(o["a_id"]), current.get(o["b_id"])
        idle = bool(o["active"]) and bool({o["a_id"], o["b_id"]} & (unenriched or set()))
        return {"id": o["id"], "kind": o["kind"], "a": public_event(o["a_id"], a),
                "b": public_event(o["b_id"], b), "note": o["note"] or "",
                "created_at": o["created_at"], "active": bool(o["active"]),
                "revoked_at": o["revoked_at"], "stale": a is None or b is None,
                "conflict": conflicts.get(o["id"]) if o["active"] else None,
                "inactive_reason": "event not enriched in the latest run" if idle else None}

    def overrides(self, query=None) -> dict:
        conn = self._read()
        try:
            current = self._current_input(conn)
            conflicts = self._conflicts(db.latest_published_run(conn))
            unenriched = self._current_unenriched(conn)
            return {"items": [self._override_item(o, current, conflicts, unenriched)
                              for o in reversed(db.overrides(conn))]}   # newest first
        finally:
            conn.close()

    def log(self, query: dict) -> dict:
        try:
            limit = int(query.get("limit", 100))
        except ValueError:
            raise AdminError(400, "limit must be a number") from None
        conn = self._read()
        try:
            return {"items": [{"id": r["id"], "at": r["at"], "action": r["action"],
                               "payload": r["payload"]}
                              for r in db.log_items(conn, min(max(limit, 1), 1000))]}
        finally:
            conn.close()

    # --- writes ---------------------------------------------------------------

    def _log(self, action: str, payload: dict):
        conn = self._conn()
        try:
            with db.write_transaction(conn):
                db.log(conn, action, payload)
        finally:
            conn.close()

    def _compute(self, conn, overrides):
        """Dry run (nothing stored): dedupe+match on the latest enriched input."""
        return pipeline.compute(conn, overrides, self.match_cfg)

    def _snapshot(self, what: str):
        db.snapshot(f"{run_stamp(what)}_{time.time_ns() % 1_000_000:06d}", self.db_path)

    @staticmethod
    def _published_note(out, eid: str) -> str:
        kept = out.final(eid)
        return f"{out.title(kept)} from {(out.data.get(kept) or {}).get('source_id')}"

    def _useful_before(self, kind: str, a: str, b: str, before) -> None:
        """Refuse a correction that cannot change anything (checked on the
        current result, before the new override exists)."""
        ta, tb = before.title(a), before.title(b)
        if kind == "split" and not (before.together(a, b) or before.is_near_pair(a, b)):
            raise AdminError(400, "these events are not merged or near each other; "
                                  "nothing to split")
        if kind == "prefer":
            if not before.together(a, b):
                raise AdminError(400, "these events are not merged together; nothing to prefer")
            if before.kept_is(a):
                raise AdminError(400, f"{ta} is already the published copy")
        if kind == "merge" and before.together(a, b) and before.kept_is(a):
            raise AdminError(400, f"already merged ({ta} is the published copy of {tb})")

    def _useful_after(self, kind: str, a: str, b: str, before, after) -> None:
        """Refuse a prefer/merge whose dry run publishes the same copy as now."""
        if kind in ("prefer", "merge") and before.together(a, b) \
                and after.final(a) == before.final(a):
            what = "already merged: " if kind == "merge" else ""
            raise AdminError(
                400, f"{what}{self._published_note(after, a)} stays the published copy "
                     "(source priority or another override), so this changes nothing: use "
                     "\"Keep the other version\" on the pair with that event instead")

    def _new_conflicts(self, before_conf: set, after, overrides) -> list[dict]:
        return [c for c in pipeline.evaluate(after, overrides) if c["id"] not in before_conf]

    def create_override(self, body: dict) -> dict:
        kind, a_id, b_id = body.get("kind"), body.get("a_id"), body.get("b_id")
        note = body.get("note") or ""
        if kind not in KINDS:
            raise AdminError(400, "kind must be split, merge or prefer")
        if not isinstance(a_id, str) or not isinstance(b_id, str) or not a_id or not b_id:
            raise AdminError(400, "a_id and b_id are required")
        if a_id == b_id:
            raise AdminError(400, "a_id and b_id must differ")
        if not isinstance(note, str) or len(note) > MAX_NOTE:
            raise AdminError(400, f"note must be text of at most {MAX_NOTE} characters")
        with self._write:
            conn = self._conn()
            try:
                self._snapshot("admin_override")
                # Checks, insert and re-run in one write transaction: any refusal
                # rolls everything back (the override is never saved).
                with db.write_transaction(conn):
                    current = self._current_input(conn)
                    if not current:
                        raise pipeline.NoInputError(
                            "No enriched events in the database: run "
                            "`python run.py enrich` (or `all --offline --mock`) first.")
                    unknown = [x for x in (a_id, b_id) if x not in current]
                    if unknown:
                        raise AdminError(400, "unknown event id: " + ", ".join(unknown))
                    src = db.latest_enrich_run(conn)
                    if any(not db.is_enriched(r) for r in db.run_events(conn, src["id"])
                           if r["id"] in (a_id, b_id)):
                        raise AdminError(400, "not enriched events are not published; "
                                              "nothing to correct")
                    active = db.overrides(conn, active_only=True)
                    for o in active:
                        if {o["a_id"], o["b_id"]} == {a_id, b_id}:
                            raise AdminError(400, f"this pair already has active override "
                                                  f"#{o['id']} ({o['kind']}); revoke it first")
                    before = pipeline.outcome(self._compute(conn, active))
                    before_conf = {c["id"] for c in pipeline.evaluate(before, active)}
                    self._useful_before(kind, a_id, b_id, before)
                    oid = db.add_override(conn, kind, a_id, b_id, note)
                    new_active = db.overrides(conn, active_only=True)
                    res = self._compute(conn, new_active)
                    after = pipeline.outcome(res)
                    # Dry run: every active override must still hold.
                    new = self._new_conflicts(before_conf, after, new_active)
                    other = next((c for c in new if c["id"] != oid), None)
                    if other is not None:
                        o = db.get_override(conn, other["id"])
                        raise AdminError(400, f"this would undo {pipeline.describe(o, after)} "
                                              f"({other['reason']}): revoke it first")
                    self._useful_after(kind, a_id, b_id, before, after)
                    mine = next((c for c in new if c["id"] == oid), None)
                    if mine is not None:
                        raise AdminError(400, f"this {kind} would not take effect: "
                                              f"{mine['reason']}")
                    pipeline.record(conn, "rebuild", res)
                    db.log(conn, "override_create", {"id": oid, "kind": kind, "a_id": a_id,
                                                     "b_id": b_id, "note": note})
                    run = db.latest_published_run(conn)
                    item = self._override_item(db.get_override(conn, oid), current,
                                               self._conflicts(run))
                    summary = self._summary(conn)
                return {"override": item, "summary": self._with_dependencies(summary)}
            finally:
                conn.close()

    def revoke_override(self, raw_id: str) -> dict:
        try:
            oid = int(raw_id)
        except ValueError:
            raise AdminError(404, "unknown override") from None
        with self._write:
            conn = self._conn()
            try:
                if db.get_override(conn, oid) is None:
                    raise AdminError(404, "unknown override")
                self._snapshot("admin_revoke")
                with db.write_transaction(conn):
                    o = db.get_override(conn, oid)
                    if not o["active"]:
                        raise AdminError(400, "override is already revoked")
                    active = db.overrides(conn, active_only=True)
                    before_conf = {c["id"] for c in pipeline.evaluate(
                        pipeline.outcome(self._compute(conn, active)), active)}
                    db.revoke_override(conn, oid)
                    new_active = db.overrides(conn, active_only=True)
                    res = self._compute(conn, new_active)
                    after = pipeline.outcome(res)
                    # Revoking should never break another override; verify it.
                    new = self._new_conflicts(before_conf, after, new_active)
                    if new:
                        x = db.get_override(conn, new[0]["id"])
                        raise AdminError(400, f"revoking this would break "
                                              f"{pipeline.describe(x, after)} "
                                              f"({new[0]['reason']})")
                    pipeline.record(conn, "rebuild", res)
                    db.log(conn, "override_revoke", {"id": oid, "kind": o["kind"]})
                    summary = self._summary(conn)
                return {"ok": True, "summary": self._with_dependencies(summary)}
            finally:
                conn.close()
