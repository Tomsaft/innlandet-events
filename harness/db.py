"""SQLite store for the pipeline's working data. The only module that runs SQL.

out/events.db is the source of truth for everything after enrich: the
dedupe/match input, their decisions, the published list the web server and
the MCP server read, and the admin overrides and log. The JSON files in out/
are still written by run.py, but only as exports (eval/ reads them).

Nothing is ever deleted: every run appends rows, overrides are revoked by
setting active = 0, and a copy goes into archive/ (snapshot(), SQLite's
online backup, archive.keep's folder convention) before a stage writes.

Portability: the SQL is kept plain (VARCHAR/TEXT/INTEGER columns, `?`
placeholders, no upserts, JSON stored as TEXT) so a later MySQL swap is a
small change limited to this file: connect() (driver and the PRAGMAs),
the placeholder style (`?` -> `%s`) and the id columns (`INTEGER PRIMARY KEY`
-> `INTEGER AUTO_INCREMENT PRIMARY KEY`). Stdlib sqlite3 only.

Schema (see SCHEMA below):
  runs       one row per stage per run: enrich, dedupe, match, rebuild (admin
             re-run). meta = JSON (enrich: what out/run.json holds).
  events     every event that enters a stage, per run (run_id, id) with the
             full event as JSON in data. Never deleted. enrichment says
             whether the LLM enriched it: 'enriched', 'not_enriched_budget',
             'not_enriched_failed', 'not_enriched_limit' or
             'not_enriched_suspect' (prompt injection suspected) (NULL in rows
             written before the column existed = enriched).
  decisions  per run and stage: merged / near_miss / skipped, with kept_id,
             dropped_id, rule ('exact_key', 'admin_merge', match rules) and
             details JSON.
  published  the final list of a run (event_id = input id of the kept copy).
  overrides  admin corrections, soft-revoked: split / merge / prefer on a
             pair, and approve_suspect / hold_suspect on one event (a_id =
             b_id) with text_hash = the reviewed source text (human review of
             a suspected prompt injection). created_by = admin user name.
  admin_log  login/logout/override actions (never a password).
"""
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from harness.archive import ARCHIVE_DIR, run_stamp

DB_PATH = Path("out/events.db")      # tests may pass another path to connect()

# Stages whose run publishes a list the web server can serve.
PUBLISHING_STAGES = ("dedupe", "match", "rebuild")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY,
        stage VARCHAR(32) NOT NULL,
        started_at VARCHAR(40) NOT NULL,
        source_run_id INTEGER REFERENCES runs(id),
        input INTEGER,
        output INTEGER,
        removed INTEGER,
        lost INTEGER,
        meta TEXT)""",
    """CREATE TABLE IF NOT EXISTS events (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        id VARCHAR(64) NOT NULL,
        position INTEGER NOT NULL,
        feed VARCHAR(32) NOT NULL,
        source_id VARCHAR(64),
        title TEXT,
        start VARCHAR(40),
        venue TEXT,
        source_url TEXT,
        data TEXT NOT NULL,
        first_seen VARCHAR(40) NOT NULL,
        last_seen VARCHAR(40) NOT NULL,
        enrichment VARCHAR(32),
        PRIMARY KEY (run_id, id))""",
    """CREATE TABLE IF NOT EXISTS decisions (
        id INTEGER PRIMARY KEY,
        run_id INTEGER NOT NULL REFERENCES runs(id),
        stage VARCHAR(32) NOT NULL,
        kind VARCHAR(16) NOT NULL,
        kept_id VARCHAR(64),
        dropped_id VARCHAR(64),
        rule VARCHAR(64),
        details TEXT,
        created_at VARCHAR(40) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS published (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        event_id VARCHAR(64) NOT NULL,
        position INTEGER NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (run_id, event_id))""",
    """CREATE TABLE IF NOT EXISTS overrides (
        id INTEGER PRIMARY KEY,
        kind VARCHAR(16) NOT NULL,
        a_id VARCHAR(64) NOT NULL,
        b_id VARCHAR(64) NOT NULL,
        note TEXT,
        created_at VARCHAR(40) NOT NULL,
        active INTEGER NOT NULL,
        revoked_at VARCHAR(40),
        text_hash VARCHAR(64),
        created_by VARCHAR(64))""",
    """CREATE TABLE IF NOT EXISTS admin_log (
        id INTEGER PRIMARY KEY,
        at VARCHAR(40) NOT NULL,
        action VARCHAR(32) NOT NULL,
        payload TEXT)""",
    "CREATE INDEX IF NOT EXISTS decisions_run ON decisions (run_id)",
    "CREATE INDEX IF NOT EXISTS events_id ON events (id)",
]


# (table, column, type) added to existing databases by connect(); portable
# ALTER TABLE ... ADD COLUMN, so old databases keep working.
MIGRATIONS = [("events", "enrichment", "VARCHAR(32)"),
              ("overrides", "text_hash", "VARCHAR(64)"),
              ("overrides", "created_by", "VARCHAR(64)")]
ENRICHED = "enriched"
# Prompt injection suspected: never public, whatever show_unenriched says
# (its title or venue can be the attack text). The admin page lists it; only
# an admin approve_suspect decision on the same source text publishes it
# (without AI summaries, see harness.stages.pipeline.approvals).
SUSPECT = "not_enriched_suspect"


def is_enriched(row: dict) -> bool:
    """An events row (or input dict) the LLM enriched; NULL = old row = enriched."""
    return (row.get("enrichment") or ENRICHED) == ENRICHED


class NoData(Exception):
    """The database (or its schema) does not exist yet."""


# Callers catch this instead of importing the driver (e.g. "database is locked").
DatabaseError = sqlite3.Error


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _loads(text):
    return None if text is None else json.loads(text)


def event_id(e: dict) -> str:
    """Stable id of an event: sha1(source_url|start), first 10 hex digits.
    A missing start hashes as "None" (such events still need an id)."""
    return hashlib.sha1(f"{e['source_url']}|{e.get('start')}".encode()).hexdigest()[:10]


def assign_ids(events: list[dict]) -> list[str]:
    """event_id for each event; a repeat within one list gets '-2', '-3' ...
    so every input of a run has its own id (none seen in the data so far)."""
    seen: dict[str, int] = {}
    ids = []
    for e in events:
        base = event_id(e)
        seen[base] = seen.get(base, 0) + 1
        ids.append(base if seen[base] == 1 else f"{base}-{seen[base]}")
    return ids


# --- connection ---------------------------------------------------------------

def connect(path=None, readonly: bool = False) -> sqlite3.Connection:
    """Open the database. Read-write creates the file and schema (idempotent).
    readonly=True never creates or changes anything (MCP, public pages) and
    raises NoData if there is nothing to read yet."""
    path = Path(path or DB_PATH)
    if readonly:
        if not path.is_file():
            raise NoData(str(path))
        conn = sqlite3.connect(path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA query_only = ON")
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='runs'"
                        ).fetchone() is None:
            conn.close()
            raise NoData(str(path))
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and _schema_pending(path):
        # A schema change (new table or column) is a write: the old file is
        # copied into archive/ first, before any DDL (CLAUDE.md), whoever
        # connects first (a stage, the admin login, a check).
        snapshot(run_stamp("migrate_db"), path)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        for stmt in SCHEMA:
            conn.execute(stmt)
        for table, column, sql_type in MIGRATIONS:   # columns added after release
            cols = [d[0] for d in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]
            if column not in cols:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
                except sqlite3.OperationalError as e:
                    # Another process added it between our check and ALTER: fine.
                    if "duplicate column name" not in str(e):
                        raise
    return conn


TABLES = ("runs", "events", "decisions", "published", "overrides", "admin_log")


def _schema_pending(path: Path) -> bool:
    """An existing database (with a runs table) that connect() would change:
    a table or a MIGRATIONS column is missing. Read-only look, no DDL."""
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "runs" not in have:
            return False                 # empty or foreign file: nothing to keep
        if set(TABLES) - have:
            return True
        return any(column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                   for table, column, _ in MIGRATIONS)
    finally:
        conn.close()


@contextmanager
def write_transaction(conn):
    """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on any exception). Takes the write
    lock up front, so whatever is read inside (e.g. the active overrides)
    cannot change before the writes land; a concurrent writer waits
    (busy_timeout) or gets DatabaseError."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def snapshot(stamp: str, path=None) -> list[Path]:
    """Copy the database to archive/<stamp>/<path> before a stage writes to it
    (CLAUDE.md: never overwrite earlier outputs; same folder convention as
    harness.archive.keep, copy only). Uses SQLite's online backup, so the
    copy is consistent even while the web server is reading or writing. An
    existing archive copy is never overwritten (a suffix is added)."""
    path = Path(path or DB_PATH)
    if path.is_absolute():
        try:                 # archive/<stamp>/<path> needs a project-relative path
            path = path.relative_to(Path.cwd())
        except ValueError:
            return []        # a test database outside the project is not an output
    if not path.is_file():
        return []
    dest, n = ARCHIVE_DIR / stamp / path, 2
    while dest.exists():
        dest, n = ARCHIVE_DIR / f"{stamp}_{n}" / path, n + 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return [dest]


# --- runs ---------------------------------------------------------------------

def start_run(conn, stage: str, source_run_id: int | None = None, meta=None) -> int:
    cur = conn.execute("INSERT INTO runs (stage, started_at, source_run_id, meta) "
                       "VALUES (?, ?, ?, ?)",
                       (stage, now(), source_run_id, None if meta is None else _dumps(meta)))
    return cur.lastrowid


def finish_run(conn, run_id: int, n_input: int, n_output: int, lost: int | None = None):
    conn.execute("UPDATE runs SET input = ?, output = ?, removed = ?, lost = ? WHERE id = ?",
                 (n_input, n_output, n_input - n_output, lost, run_id))


def _run(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d["meta"] = _loads(d.get("meta"))
    return d


def get_run(conn, run_id: int) -> dict | None:
    return _run(conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())


def latest_run(conn, stages) -> dict | None:
    marks = ", ".join("?" for _ in stages)
    return _run(conn.execute(f"SELECT * FROM runs WHERE stage IN ({marks}) "
                             "ORDER BY id DESC LIMIT 1", tuple(stages)).fetchone())


def is_halted(run: dict | None) -> bool:
    """An enrich run the kill switch quarantined (harness/safety.py): its
    inputs are stored, but nothing is ever published from it."""
    return bool(((run or {}).get("meta") or {}).get("halt"))


def enrich_runs(conn, limit: int = 50) -> list[dict]:
    """The newest enrich runs, newest first (halted ones included)."""
    rows = conn.execute("SELECT * FROM runs WHERE stage = 'enrich' ORDER BY id DESC LIMIT ?",
                        (limit,)).fetchall()
    return [_run(r) for r in rows]


def latest_enrich_run(conn) -> dict | None:
    """Newest enrich run that was not halted: the input every dedupe, match
    and admin re-run works on."""
    for row in conn.execute("SELECT * FROM runs WHERE stage = 'enrich' ORDER BY id DESC"):
        run = _run(row)
        if not is_halted(run):
            return run
    return None


def latest_published_run(conn) -> dict | None:
    """Newest finished dedupe/match/rebuild run that is newer than the newest
    enrich run that was not halted (an older list would be stale, as the JSON
    files were). A halted enrich run therefore leaves the last good published
    run live."""
    enrich = latest_enrich_run(conn)
    marks = ", ".join("?" for _ in PUBLISHING_STAGES)
    row = conn.execute(f"SELECT * FROM runs WHERE stage IN ({marks}) AND output IS NOT NULL "
                       "AND id > ? ORDER BY id DESC LIMIT 1",
                       (*PUBLISHING_STAGES, enrich["id"] if enrich else 0)).fetchone()
    return _run(row)


# --- events (stage inputs) ----------------------------------------------------

def add_events(conn, run_id: int, rows: list[dict]):
    """rows: {id, feed, data, enrichment?} (default 'enriched'). first_seen is
    carried over from earlier runs."""
    t = now()
    for pos, r in enumerate(rows):
        e = r["data"]
        first = conn.execute("SELECT MIN(first_seen) FROM events WHERE id = ?",
                             (r["id"],)).fetchone()[0]
        conn.execute(
            "INSERT INTO events (run_id, id, position, feed, source_id, title, start, venue, "
            "source_url, data, first_seen, last_seen, enrichment) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, r["id"], pos, r["feed"], e.get("source_id"), e.get("title"),
             e.get("start"), e.get("venue"), e.get("source_url"), _dumps(e), first or t, t,
             r.get("enrichment") or ENRICHED))


def run_events(conn, run_id: int) -> list[dict]:
    """Inputs of a run in their original order: {id, feed, data, ...}."""
    rows = conn.execute("SELECT * FROM events WHERE run_id = ? ORDER BY position",
                        (run_id,)).fetchall()
    return [{**dict(r), "data": _loads(r["data"])} for r in rows]


def suspect_data(conn) -> list[tuple[str, dict]]:
    """(event id, data) of every row an enrich run (halted or not) held as
    suspect, oldest first."""
    rows = conn.execute("SELECT e.id, e.data FROM events e JOIN runs r ON r.id = e.run_id "
                        "WHERE r.stage = 'enrich' AND e.enrichment = ? "
                        "ORDER BY e.run_id, e.position", (SUSPECT,)).fetchall()
    return [(r["id"], _loads(r["data"])) for r in rows]


def latest_event(conn, eid: str) -> dict | None:
    """Newest stored copy of an event (any run), or None."""
    row = conn.execute("SELECT data FROM events WHERE id = ? ORDER BY run_id DESC LIMIT 1",
                       (eid,)).fetchone()
    return None if row is None else _loads(row["data"])


# --- decisions and published list ---------------------------------------------

def add_decision(conn, run_id: int, stage: str, kind: str, kept_id, dropped_id,
                 rule, details):
    conn.execute("INSERT INTO decisions (run_id, stage, kind, kept_id, dropped_id, rule, "
                 "details, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (run_id, stage, kind, kept_id, dropped_id, rule, _dumps(details), now()))


def decisions(conn, run_id: int) -> list[dict]:
    rows = conn.execute("SELECT * FROM decisions WHERE run_id = ? ORDER BY id",
                        (run_id,)).fetchall()
    return [{**dict(r), "details": _loads(r["details"])} for r in rows]


def add_published(conn, run_id: int, rows: list[tuple[str, dict]]):
    for pos, (eid, e) in enumerate(rows):
        conn.execute("INSERT INTO published (run_id, event_id, position, data) "
                     "VALUES (?, ?, ?, ?)", (run_id, eid, pos, _dumps(e)))


def published(conn, run_id: int) -> list[dict]:
    """[{event_id, data}] in published order."""
    rows = conn.execute("SELECT event_id, data FROM published WHERE run_id = ? "
                        "ORDER BY position", (run_id,)).fetchall()
    return [{"event_id": r["event_id"], "data": _loads(r["data"])} for r in rows]


# --- overrides ----------------------------------------------------------------

def overrides(conn, active_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM overrides" + (" WHERE active = 1" if active_only else "")
    return [dict(r) for r in conn.execute(sql + " ORDER BY id").fetchall()]


def get_override(conn, oid: int) -> dict | None:
    row = conn.execute("SELECT * FROM overrides WHERE id = ?", (oid,)).fetchone()
    return None if row is None else dict(row)


def add_override(conn, kind: str, a_id: str, b_id: str, note: str = "",
                 text_hash: str | None = None, created_by: str | None = None) -> int:
    cur = conn.execute("INSERT INTO overrides (kind, a_id, b_id, note, created_at, active, "
                       "text_hash, created_by) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                       (kind, a_id, b_id, note, now(), text_hash, created_by))
    return cur.lastrowid


def revoke_override(conn, oid: int):
    """Soft revoke: never DELETE."""
    conn.execute("UPDATE overrides SET active = 0, revoked_at = ? WHERE id = ?", (now(), oid))


# --- admin log ----------------------------------------------------------------

def log(conn, action: str, payload=None):
    conn.execute("INSERT INTO admin_log (at, action, payload) VALUES (?, ?, ?)",
                 (now(), action, _dumps(payload or {})))


def log_items(conn, limit: int = 100) -> list[dict]:
    rows = conn.execute("SELECT * FROM admin_log ORDER BY id DESC LIMIT ?",
                        (limit,)).fetchall()
    return [{**dict(r), "payload": _loads(r["payload"])} for r in rows]
