# Innlandet Events Harness
Aggregates public event calendars for Innlandet (start: Hamar), normalises
them with an LLM, and publishes them (NO/EN summaries on the page; DE is also generated) on a web page and an MCP server for youth (13–21) and pensioners (67+) in Innlandet.

## Run (Python 3.14, venv at .venv)
- Probe: `$env:CRAWLER_CONTACT = "<contact>"; python run.py probe` (required)
- Enrich: `python run.py enrich`; add `--mock` for the mock LLM
- Other flags: `--offline`, `--max-pages N`, `--limit N`
- Whole chain + all checks: `python run.py all --offline --mock`
- Web + admin: `python run.py serve` → `/` and `/admin` (demo login admin / 123)

## Data
- SQLite (`out/events.db`, stdlib sqlite3) is the source of truth; all SQL
  lives in `harness/db.py` (portable, so MySQL stays a later option).
- JSON in `out/` is still written only because eval/ reads it; keep it unchanged.
- No event may disappear: every upcoming event is stored, and every input of
  a publishing run (dedupe/match/rebuild) is published, merged into a
  published one, or marked not enriched (budget/failed/limit/suspect; hidden
  publicly unless `show_unenriched`, and suspect always hidden). An enrich run halted by the kill switch
  is stored in full but never published; the last good published set stays
  live (docs/safe-operation.md). The per-run audit must report 0 lost.
- Admin corrections (overrides) and admin_log are never deleted; revoke is soft.
  Override changes snapshot the DB first; login/logout log rows are
  append-only and not snapshotted (so failed logins can't fill archive/).
- Our own SQLite checks live in `checks/` (editable); eval/ is the course's.

## Rules
- Never edit eval/ without asking.
- Never edit harness/budget.py (copied unchanged from course starter code).
- Every model-calling loop must use Budget.
- No personal data: no performer, contact or organiser-person fields.
- Public sources only; respect robots.txt and each source's terms.
- Always open files with encoding="utf-8".
- Never overwrite earlier outputs: before a stage writes a file, pass the old
  one to `harness.archive.keep` (move outputs, copy inputs). Never delete
  `archive/`. Snapshot `out/events.db` (`db.snapshot`) before a stage writes to it.
- stdlib + requests + PyYAML + beautifulsoup4 only.

## Agents (.claude/agents/)
The main session is the master: it talks with the user, plans, and delegates.
- `backend`: Python in harness/, run.py, config/, checks/ (not harness/web/static/)
- `frontend`: harness/web/static/ only
- `qa`: read-only, independent check of every change before it goes to the user
Workflow: agree the task with the user, brief backend and/or frontend (they
can run in parallel when they don't depend on each other), then send qa the
original task and changed files, never the implementer's report. If an API
response changes, brief the other agent. Fix QA findings through the owning
agent, then re-run qa. Only the master commits, and only when the user asks.
