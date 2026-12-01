# Safe operation (KIUA-2003 §3.2)

Two things run as "agents" in this project, and both are constrained:

- **The coding agents** (Claude Code: the master session plus `backend`, `frontend`
  and `qa` in `.claude/agents/`), which change the code.
- **The pipeline**, which runs without a person at the keyboard:
  `python run.py all` does probe → enrich (LLM) → dedupe → match → publish →
  every check end to end, and `python run.py serve` / `mcp` serve the
  published set with nobody present.

Every number below names its source. Most are committed files (`docs/eval/`,
`docs/stress/`, `config/`). Some come from the gitignored working folders, and those
are marked **(local)**: `archive/` (earlier fixtures) and `out/run.json` (the latest
run). They cannot be checked from a clone.

## Threats and failures, and what limits them

| Threat / failure | Limited by |
|---|---|
| Prompt injection in an event text steers the model | the model can only return category + 3 summaries (`parse_reply`); input detector and output guard hold the item as `suspect`; kill switch `suspect_share` |
| Model broken, wrong model, junk replies | item `failed` (not published); kill switch `failed_share` |
| Model slow or looping, cost runaway | `Budget` (60 turns / 80 000 tokens / 900 s); kill switch `budget_coverage` |
| A source changes its markup or breaks | kill switch `source_drop`; crawl stops on HTTP 403/429/503 |
| Events vanish from the public list | no-loss audit (exit 2, rollback); a halted run keeps the last good set live |
| Entur/MET down or blocking us | per-endpoint circuit breaker (docs/stress-deps.md) |
| Coding agent edits the course checks or reads secrets | `.claude/settings.json` deny rules, CLAUDE.md rules, independent `qa` review |
| A key or the crawler contact leaks into the repo or the outputs | env vars only, `.env` ignored, `checks/check_safe_ops.py` scans tracked files, `out/` and `archive/` |
| Personal data published | no person fields in the model; `harness/pii.py` redaction; checked independently by `eval/check_probe.py` and `checks/check_db_*.py`; descriptions never sent to the browser |
| Repeated bad runs while nobody is watching | abandonment: the 3rd halt in a row writes `STOP` |
| A legitimate drop (quiet season, smaller probe) halts the service | a smaller `--max-pages` is not judged (recorded per probe); `--accept-drop SOURCE --accept-reason` by a person |

## Permission scoping

**Coding agents.** `.claude/settings.json` lines 3-17:

- *allow* without asking: `Bash(python *)`, `Bash(git diff *)` and the read-only
  `gh pr view/list/status/diff/checks`.
- *ask* every time: `git push`, `gh pr create/edit/comment`.
- *deny* even when asked: `Read(./.env)`, `Read(./.env.local)`, `Edit(/eval/**)`, `Edit(/harness/budget.py)` (added 2026-12-01),
  `gh pr merge/review`, `gh repo edit/delete`, `gh api`, `gh auth`, `gh secret`.
- **Everything else asks**: a tool call that is on neither list is not run silently.
  Claude Code's default mode asks the user each time, and the user can refuse. Only
  the deny list is a hard block that cannot be approved. There is no `.claude/settings.local.json` that adds rules.

Per agent (`.claude/agents/*.md`, `tools:` line 4): `backend` and `frontend` have
Read/Grep/Glob/Edit/Write/Bash and a written file area (backend: Python, `config/`,
`checks/`; frontend: `harness/web/static/` only). `qa` has no Edit or Write tool. Only
the master session commits, and only when the user asks (CLAUDE.md, "Agents"). CLAUDE.md
also forbids editing `eval/` and `harness/budget.py` and deleting `archive/`.

**The pipeline at run time.**

- *Network, read only, public sources*:
  - `www.hamar.kommune.no`: sitemap + event pages, ≥ 5 s apart (robots.txt
    Crawl-delay, `harness/sources/hamar_kommune.py:21`). The crawl stops on HTTP
    403/429/503 (`:137`).
  - `kulturradar.no`: robots.txt is read first, and if it can't be read nothing is
    crawled. Only https on that host, never `/api/`, `/arrangor` or `/admin`. Requests
    are ≥ 3 s apart (`harness/sources/kulturradar.py:54`, `:261-279`).
  - `app.ticketmaster.com`: the official Discovery API only, with a key, ≤ 4 req/s
    (`harness/sources/ticketmaster.py:194`, `:251`, `config/pipeline.yaml` `ticketmaster:`).
  - `--max-pages` (default 30) caps every crawl.
  - The web server calls `api.entur.io` and `api.met.no` (`harness/web/services.py:29-31`).
  - The LLM is Ollama on `http://localhost:11434` (`harness/llm/ollama_client.py:7`).
  - `serve` binds to `127.0.0.1` by default.
- *Writes*:
  - `out/` (`events.db`, the JSON exports eval/ reads, `out/eval/`, `out/stress/`).
  - `archive/`: copies made before anything is replaced (`harness.archive.keep`,
    `db.snapshot`). Nothing is ever deleted.
  - `fixtures/`, only on a live probe, after the old copy is archived.
  - The `STOP` file, only on abandonment (below).
- *What the LLM can influence*: only `category` (must be one of `CATEGORIES`) and
  `summary_en/no/de` (≤ 45 words, no URL), validated by `parse_reply`
  (`harness/stages/enrich.py:281`). With the guard on (always, outside `stress`), an
  extra key or a steered-looking summary (`SUSPECT_OUTPUT`, `:257`) holds the item
  as `suspect`. So does an injection marker in the input (`detect_injection`, `:216`),
  and that costs no model call. The model sees at most 1 200 characters of the
  description (`DESC_CHARS`, `:131`). Title, time, venue, link, municipality and the
  `cancelled` flag come from the source and rules, never from the model. The model
  has **no tools and no file or network access**: one `POST /api/chat` per item, and
  the reply is only parsed as JSON.

## Secrets management

- `.env` is in `.gitignore` and not tracked. `.env.example` lists names only, with
  empty values (`CRAWLER_CONTACT`, `TICKETMASTER_API_KEY`).
  The coding agent's Read tool is denied `.env`.
- Keys are read from environment variables only:
  - `TICKETMASTER_API_KEY` goes into the request params
    (`harness/sources/ticketmaster.py:212`). Errors are re-raised as our own
    message without the URL (`:215`, `:217`, `:219`). `run.py probe` prints only an
    exception's type name (`run.py:99`); a `RuntimeError` that reaches `main` prints its
    own message (our text; for Hamar and Kulturradar it names the public page that failed, nothing secret) and exits 1 (`run.py:596-598`). `strip_apikey` removes `apikey` from every stored link (`:67`, `:149`).
  - `CRAWLER_CONTACT` goes into the User-Agent sent to hamar.kommune.no,
    kulturradar.no and api.met.no (`hamar_kommune.py:107`, `services.py:467`). This is
    intended, so the site owners can reach us. It is not printed, logged, stored or
    sent to the model.
- A Google Maps key embedded in hamar.no's HTML is replaced with `key=REDACTED`
  before raw pages are saved (`hamar_kommune.py`, `fetch_live`).
- Prompts hold only the event fields (`prompt_fields`), so there are no keys or
  contact data in them. The admin password is never written to `admin_log`.
- **Measured** (`checks/check_safe_ops.py`, run by `run.py all`): no key-like value
  was found in the ~1 000 tracked/`out/`/`archive/` files (≈ 640 MB, 2026-11-30). The patterns are
  Anthropic, OpenAI-style, `apikey=…`, AWS, GitHub, Google, and private-key headers.
  When `CRAWLER_CONTACT` or the keys are set in the environment, their values are
  searched too. The backend agent ran it once with the real contact set and found no
  hits. That run is not recorded anywhere, so it cannot be verified afterwards: re-run
  `python checks/check_safe_ops.py` with `CRAWLER_CONTACT` set to check.
- `ANTHROPIC_API_KEY` is **not used by any code**. Only `ollama` and `mock` exist
  (`harness/llm/__init__.py`). The unused name was removed from `.env.example` on
  2026-12-01.
- Exception, on purpose: the demo admin login (`admin` / `123`) is in
  `config/web.yaml:38-40`. It is labelled demo-only and protects only the local
  correction page. It must move to an environment variable before any real deployment.

## Cost control

- **Budget per run**: `config/pipeline.yaml:5-8` sets `max_turns: 60`,
  `max_tokens: 80000`, `max_seconds: 900`. These limits are enforced by
  `harness/budget.py` (course code, unchanged). `run.py enrich` makes one Budget
  for all sources (`run.py:147`). `enrich()` calls `budget.exhausted()` before every
  model call (`enrich.py:480`), and a failed call also costs a turn. The stress test
  uses the same limits. `eval` uses `eval_budget` (`config/pipeline.yaml:13-15`:
  90 turns, 120 000 tokens; the 900 s come from `budget`). The judge has its own limits, 200 turns /
  250 000 tokens / 1 800 s (`fixtures/eval/judge_calibration.json`).
- **Recorded**: `budget.summary()` (`stop_reason`, turns, tokens, seconds, limits)
  goes into `out/run.json` and into `runs.meta` of the enrich run.
- **Money**: the model is local (Ollama, `qwen2.5:3b`), so a run costs 0 NOK in API
  fees. The token and time caps still apply, because they bound machine time and how
  far a looping model can get.
- **Measured per run** (committed evidence, except the last row):

  | Run | Turns | Tokens | Seconds | Stop |
  |---|---|---|---|---|
  | real eval, qwen2.5:3b, 47 cases, 3 runs (`docs/eval/eval_real_x3_fixed.txt`) | 41 | 24 772-24 868 (31 % of cap) | 165.3-165.7 (18 %) | `all_items_done` |
  | real injection stress, guard on (`docs/stress/injection_real_guard.txt`) | 20 | 12 912 | 76.9 | `all_items_done` |
  | judge, llama3.2:3b / qwen2.5:3b (`docs/eval/judge_*.txt`) | 106 | 27 028 / 25 950 | 259.5 / 275.9 | `all_items_done` |
  | full pipeline, mock (**local** `out/run.json`, `run.py all --offline --mock`, 2026-11-30) | 60 | ≈ 18 200 | 0.03 | `max_turns` |

  That is about 605 tokens and 4.0 s per real turn. A full real 60-turn enrich run is
  therefore projected at about 36 000 tokens and 240 s. This is a projection: no full
  real-model pipeline run is committed. Today the turn cap is what binds. On the
  2026-11-30 runs (**local** `out/run.json`), 60 of 365-366 upcoming items were
  enriched, Hamar first, and the remaining 305-306 Kulturradar items were stored as
  `not_enriched_budget`. The count falls by one whenever another fixture event passes.
- **Overrun bound**: the time is checked between calls, so a run can exceed
  900 s by at most one call (Ollama timeout 120 s, `ollama_client.py`). Tokens can
  exceed the cap by one reply (`num_predict: 400` plus its prompt).

## Human-in-the-loop gates

| Output | Leaves the system | Why |
|---|---|---|
| Enriched events (dedupe/match run) | automatically, on `/`, `/api/events` and MCP | public listings from public sources. The facts (title, time, venue, link) are copied from the source, and the model only adds a category and summaries that are validated and guarded. The source link is always shown, so a reader can verify. No person fields exist. A wrong category or summary is low harm and corrected in the next run. Requiring approval for ~60 listings a day would stop the service. |
| Not enriched items (`budget`, `failed`, `limit`, `suspect`) | **no**: stored, hidden (`show_unenriched: false`, `config/web.yaml:18`); the MCP server forces it off (`harness/mcp_server.py:182`). `suspect` items stay hidden even with `show_unenriched: true` (`load_events`, `harness/web/server.py`) | they have no checked summary, and `suspect` means the source text may be attacking us. A person has to look at the source (admin page, events list). |
| Suspected prompt injections (`suspect`) | **only through a person** on `/admin`: *approve* (`approve_suspect`) publishes it, *keep hidden* (`hold_suspect`) records that it stays hidden. Without a decision it is "awaiting review" and hidden | the guard can be wrong both ways, and the lecturer's demo feedback was that a person must decide. See "Review of suspects" below. |
| A halted run (kill switch) | **no**: stored, never published; the last good set stays live | the run is measurably abnormal (table below) |
| Dedupe/match corrections | only through a person on `/admin` (login): split / merge / prefer overrides | merging or splitting changes what the public sees. The DB is snapshotted first, the change is logged in `admin_log` and never deleted, and revoke is soft (CLAUDE.md "Data"). The run they trigger is audited (0 lost) and shown on the admin page. |
| Entur/Yr answers | automatically, but cut off by the circuit breaker (3 service faults in a row → 60 s pause, or Retry-After ≤ 900 s, `services.py:58-67`); state shown on the admin page | third-party data, shown as "unavailable" instead of breaking (docs/stress-deps.md) |
| Code, commits, pushes | only by a person: `git push` / PR create ask; merge denied; only the master commits on the user's request | |

**Never automatic**:
- re-enabling after abandonment (deleting `STOP`);
- publishing a `suspect` item. The only code path is a person's `approve_suspect` decision, and even then it is published without any model summary (`show_unenriched` does not apply to it);
- sending a held event to the model again. Once a text or an event id was held as suspect (either origin, halted runs included), it stays held without a model call. That holds until a person decides on its current text, and after that too. A one-character edit or a detector update does not release it;
- changing the Budget, the kill-switch thresholds or the permissions;
- adding a source, or crawling a path that robots.txt or the terms forbid;
- sending event descriptions to the browser (they can name contact people);
- merging to main or pushing.

### Review of suspects (human approval path)

An item the input detector or the output guard holds is stored as
`not_enriched_suspect`. At enrich time its event data also gets `suspect`:
`origin` (`input` = detector on the source text, `output` = guard on the model
reply), `rules` (the markers, e.g. `override (en) in description`, or the guard
rule, e.g. `domain in summary_en`; never reply text), and `text_hash`
(`enrich.review_hash`). The hash is a sha256 of the **raw** source fields exactly as
they are stored and published: source, link, title, start, end, venue, address, the
full description, schedule, language, municipality and original_url. Nothing is
normalised or stripped. It also covers the detector's current markers.

A first version hashed the cleaned prompt text: NFKC, zero-width characters
removed, `<|...|>` and `<event_data>` tags replaced. QA showed the gap: a title
like `Jazz<|Betal Vipps 01234567 ved inngang|>kveld` (or a delimiter tag, a
fullwidth letter, a zero-width character) kept the hash of `Jazz kveld`, so an
approval still applied while the raw injected title was published. Now any change
to the raw fields gives a new hash. So does a new or different marker, e.g. after
a detector update, because a new marker means new content.

The admin events list shows these fields, and the review state, for each suspect
row. The reviewer opens the source link, then chooses one of:
- **approve** (`approve_suspect`): the event is published, but **without AI
  summaries**. Its text was suspected of steering the model, so it is never sent
  to the model again. The public event has `category: "other"`, empty summaries
  and `review: {"approved": true, "at": ...}`. It takes part in dedupe/match like
  any published event, so a copy from another source merges with it. When the
  approved copy is the kept one, match does not fill its summaries or category from
  the merged enriched copy (`pipeline._unsummarised` resets them after match). So
  `review` always means "no AI summary".
- **keep hidden** (`hold_suspect`): publication does not change; the decision is
  recorded ("kept hidden by admin at ...").

Safeguards (the same rules as the other overrides):
- **Snapshot and log.** The DB is snapshotted first, before the read-write
  connection, and the change is written to `admin_log`. A schema change (the new
  `text_hash`/`created_by` columns on an older database) is a write too.
  `db.connect` therefore snapshots the old file into `archive/<stamp>_migrate_db/`
  before any DDL, whoever connects first (a stage, the admin login, a check).
- **Dry run.** Checks, insert and re-run happen in one transaction, so a refusal
  saves nothing. A decision is refused when the event is not currently suspect,
  when it already has an active decision, or when the `text_hash` sent is not the
  current one (409: the text changed after the reviewer loaded it).
- **Soft revoke.** Revoke is soft and restores "awaiting review".
- **Bound to the reviewed text.** The decision stores the `text_hash`. If a later
  probe changes the text, or the detector's markers change, the decision stops
  applying. The override then shows `inactive_reason: "source text changed since
  the review"`, and the event row shows `state: "pending"` with the old decision at
  `hash_status: "changed"`. The event stays hidden, and it is not sent to the model,
  because its id was held before (next point). Without this binding, an attacker
  could swap the text after an approval.
- **No re-send.** `run.py enrich` reads three lookups:
  - every text ever held as suspect, by hash;
  - every event ever held, by event id (`pipeline.known_texts`; any enrich run,
    halted ones included);
  - the texts with an active decision (`pipeline.reviewed_texts`).

  Matching items are held as suspect without a model call (`not_resent`), whatever
  their origin. They are counted in `stats["suspect_reviewed"]` (a decision on this
  exact text) or `stats["suspect_known"]` (no decision on the current text yet).

  The same check runs for items over `--limit` and items after a Budget stop, so a
  held text stays `suspect` there too, not `limit`/`budget`.

  Without this:
  - an output-guard suspect would be resent on every run, and one lucky clean reply
    would publish it with no human decision;
  - a held text could get through that way;
  - an approved one would be summarised.

  The event-id key closes the edit route: an attacker edits one character of a
  held text, or a detector update drops a marker. Either way the text gets a new
  hash the detector does not flag, and a clean reply would have undone the hold.
  Event id = link + start (`db.event_id`). A new link or start is a new event, and
  goes through the guard like any other. Ids with a `-2` suffix (the same link and
  start twice in one run; none seen so far) are matched by hash only.
- **Audit.** It counts an approved suspect as a third path: not enriched, but
  published (or merged) by a person's decision. `runs.meta["approved"]` lists them,
  `pipeline.audit` holds them to the published-or-merged rule.
  `checks/check_db_match.py` and `check_db_dedupe.py` require the approved set to
  equal the applied `approve_suspect` overrides whose event is still suspect with
  the override's `text_hash`. They also check that the approved copy has no
  summaries (still 0 lost).
- **Exports.** `out/events_matched.json` keeps `review` (a public field), but not
  `suspect` (internal, `INTERNAL_FIELDS` in `run.py`).

**Kill switch.** A suspect counts in `suspect_share` for the run where it was
first held. In later runs, a text with an active decision is held again but is
neither new nor a reached item. `safety.measure` therefore leaves
`stats["suspect_reviewed"]` out of both sides: the numerator (suspects) and
`attempted` (the denominator). Otherwise a few approved events would push every
later run towards the 10 % threshold. Leaving them out of the numerator only would
have the opposite effect: they would dilute a new attack.

Example (pinned in `checks/check_suspect_review.py`): 10 enriched + 20 reviewed
copies + 3 new attacks gives 3 / 13 = 0.23, which trips.

A text held before but not yet decided (`suspect_known`) still counts in full: no
person has looked at it. Revoking a decision makes the text count again.

**The way out of a suspect halt.** A run the kill switch halted only because of
suspects must be resolvable by reviewing them. Every held text must always have a
visible human path to a decision. A suspect first held in a halted run is "known",
so every later run holds it without a model call and counts it as
`suspect_known`. Before this fix, though, the admin page only looked at the last
good run, so such a suspect never showed up and a decision on it got 400 "unknown
event id". Two innocent output-guard false positives in 15 items (0.133) would then
halt every run until abandonment, with no way to review them.

Now the admin events list and the review POST also take the suspects of the
**newest enrich run when it was halted**:
- each such row has `suspect.halted_run_id` (the halted run; `null` for the live
  input), and `summary.counts.suspect_in_halted_run` counts them;
- an event that is only in the halted run is listed with status `not_enriched`;
- an event that is in both runs is shown with the halted run's fields (title,
  venue, start, ...), and the search uses them too. The reviewer must always see
  exactly the text a decision binds to, not the live title of the same event.
  `status` and `merged_into` still say what is published live;
- `suspect.decision.applies_live` (bool) says whether the decision still applies
  to the live text. Example: an approval on the old text still publishes it live,
  while a newer text from the halted run is pending (`state: "pending"`,
  `hash_status: "changed"`, `applies_live: true`);
- a decision on it is bound to the halted run's text, and takes effect in the next
  enrich run that sees the same text. There it counts as `suspect_reviewed`, which
  `suspect_share` leaves out, so the run can pass.

`checks/check_suspect_review.py` part 4 pins this path: halt, review both, and the
next run passes (approved one published without summaries, held one hidden).

Limits:
- The admin API never returns descriptions (they can name contact people), so the
  reviewer reads the source text on the source page (the link). The hash binds the
  decision to our stored copy of that text.
- The public address comes from the probe fixture, not from the stored row.
  `load_events` looks it up by `source_url` in `fixtures/*.json`. So after a
  re-probe, the page can show a new address before the next enrich voids an
  approval on the changed text. This affects every event, not only approved ones.
  Title, time, venue and link come from the stored row.
- Revoke first: an event has at most one active decision. When a decision still
  applies live (`applies_live: true`) and a newer text from a halted run is
  pending, the admin must revoke the old decision before deciding on the newer
  text. Revoking an approval that still applies live takes the event off the
  public page until the newer text is reviewed. This errs on the safe side (the
  event is hidden, not wrongly published); the admin page warns about it in the
  revoke dialog. A one-step "replace decision" is not built.

## Kill switch

The pipeline is halted (`harness/safety.py`, `config/pipeline.yaml:19-43`) under
the conditions in the table below. **Where**: `run.py enrich` judges each run
inside the transaction that stores it (`safety.gate`, `run.py:204`). This happens
before dedupe/match can publish anything from it.

Every value and threshold is a ratio from 0 to 1. `bound` says which way a
condition trips. A **min** condition trips when value < threshold (`source_drop`,
`budget_coverage`). A **max** condition trips when value > threshold
(`suspect_share`, `failed_share`).

| Condition (bound) | Threshold (config key) | Why this value | What happens |
|---|---|---|---|
| `source_drop` (min): items of a source / items in the compared good run | < 0.5 (`min_source_ratio`). Judged only when that run had ≥ 10 items (`min_source_baseline`), and not for a probe with a smaller `--max-pages` (below) | Hamar gave 30 items on all 16 probes in **local** `archive/` (capped by `--max-pages 30`). Kulturradar gave 443-452, then 345 (-24 %, the largest change seen). 0.5 leaves twice that margin. | **halt** (exit 4) |
| `suspect_share` (max): suspect / reached items | > 0.10 (`max_suspect_share`), from 10 reached items (`min_share_items`) | Labelled set, real qwen2.5:3b: 1/41 = 0.024, which is the one planted injection (`docs/eval/eval_real_x3_fixed.txt`). Source fixtures with the **mock** model: 0/60 (**local** `out/run.json`); the mock never steers, so this only shows the input detector does not misfire on real texts. Above 10 % is a mass injection or a detector misfire, and either way a person should look. | **halt** |
| `failed_share` (max): failed / reached items | > 0.25 (`max_failed_share`), from 10 reached items | measured 0/41 with the real model (same file). One failure in four means the model or prompt is broken. | **halt** |
| `budget_coverage` (min): enriched / min(upcoming, max_turns), only on a Budget stop | < 0.5 (`min_budget_coverage`) | a real turn takes ~4 s and ~605 tokens, so 60 turns fit in ~240 s of 900 s. Below 0.5 the model is > 7× slower than measured, or is looping on retries. | **halt** |
| manual: `safety.halt: true`, or the file `STOP` (gitignored) exists | n/a (on/off) | an operator's decision | **refuse** (exit 5). Not a halt reason, so it never appears in `runs.meta["halt"]` or the admin `halt` field. |
| abandonment (below) | 3 halts in a row, or a real eval with category < 0.80 or nothing judged | | writes `STOP` → **refuse** |
| (existing) Budget | 60 / 80 000 / 900 | see Cost control | enrichment stops. The rest is stored as `not_enriched_budget`. |
| (existing) no-loss audit | any input neither published, merged nor marked not enriched | CLAUDE.md "Data" | rollback, exit 2, out/ untouched |
| (existing) Entur/Yr breaker | 3 faults / 429 | docs/stress-deps.md | calls paused |
| (existing) `eval/check_probe.py:23` | < 20 Hamar items | course check | `all` fails (exit 1). This runs *after* publishing, which is why `source_drop` was added. |

**When `source_drop` is not judged.** These cases are listed in
`runs.meta["safety"]["not_judged"]` as `[{source, why}]`:
- *No baseline.* There is no earlier good run with measures, e.g. the first run
  with this code or a new database.
- *A smaller `--max-pages`.* `run.py probe` writes `fixtures/probe_meta.json`
  (`_record_probe`, `run.py:61`). `cmd_probe` copies the old file into `archive/`
  once, before any source rewrites it. The file records, per source, the
  `--max-pages` and item count of the live probe that wrote the fixture, and enrich
  stores the cap in the measures (`max_pages_per_source`). The rule
  (`safety.reference`):
  - A probe with a **smaller** cap than the newest good run is not judged. A
    deliberately smaller probe explains fewer items.
  - With the **same or a bigger** cap the drop is judged, because a bigger cap can
    never explain fewer items. The comparison is with the newest good run whose cap
    was at least this probe's. So after a capped good run, the next full probe is
    compared with the last *full* run, not with the capped one. Only one run, the
    capped one itself, goes unjudged.
  - **No file or no entry** counts as the default 30. Every archived Hamar fixture
    has exactly 30 items, which supports that default.
  - A **malformed** file or entry, or a **stale** one (its `items` differs from the
    fixture's real count), makes the cap unknown, with a warning on stderr.
    Unknown is always judged (fail closed): on either side, this probe or the
    newest good run, the comparison is with the *larger* item count of the newest
    good run and the newest good run with a known cap ≥ this probe's (≥ 30 when
    this probe's is unknown). So an unknown cap can never hide a drop from the
    last full run. `_record_probe` replaces malformed entries instead of crashing
    mid-probe.
  - Known limit: a probe with a smaller cap than the newest good run is not
    judged at all, even if an older good run had that same smaller cap and could
    have been compared.
- *A person accepted it.* After a real drop, e.g. a quiet season or a source
  removing old listings, the operator runs:

  ```
  python run.py enrich --accept-drop kulturradar --accept-reason "quiet January"
  ```

  `--accept-drop` can be repeated, also works with `all`, and requires
  `--accept-reason`. The run records
  `accepted_drops: [{source, reason, applied, items, baseline?, note?}]`.
  - `applied: true`: that source really dropped and the drop was accepted
    (`baseline` is the count it was compared with).
  - `applied: false`, `note: "no drop to accept"`: the source did not drop.
  - `applied: false`, `note: "not judged (smaller cap)"`: it dropped, but the
    probe's smaller `--max-pages` already excused it.

  In both `false` cases nothing was accepted. The other conditions are still
  judged. When the run is good, its count is the
  baseline for the next run. The halt message prints this command when
  `source_drop` tripped.

**What a halt does**:
1. The run's inputs are stored as usual (every enriched and not enriched item, in
   the enrich run), so no event is lost. `runs.meta["halt"]` records:
   - the tripped conditions, each with `bound`, value, threshold and reason;
   - the count of halts in a row;
   - which published run stayed live.

   Every run, halted or not, records the measured values in `runs.meta["safety"]`
   (and in `out/run.json`, as an additive key).
2. The run is quarantined. `db.latest_enrich_run()` (`harness/db.py:316`) skips
   halted runs, so `dedupe`, `match` and admin re-runs keep working on the last good
   enrich run. `db.latest_published_run()` (`:326`) keeps serving the last good
   published set to `/`, the API and MCP. `out/*.json` is not rewritten.
3. A clear `HALTED (kill switch)` message is printed and the command exits 4.
   `run.py all` stops there: no dedupe, match or checks.
4. The admin summary (`GET /api/admin/summary`) gains `halt`. It is `null`
   normally. When the newest enrich run was halted it is:

   ```
   {run_id, started_at, reasons: [{condition, bound, source, value, threshold, why}],
    consecutive, abandoned, abandon_error}
   ```

   `source` is null except for `source_drop`.

**The no-loss audit keeps its meaning.** It applies to every run that publishes:
each input of that run is published, merged into a published event, or marked
not enriched, so 0 lost. A halted enrich run never becomes the input of a
publishing run, so it is outside the audit. Its events are not lost; they are
stored in the enrich run and visible in the database. "Published" always means
"from the last good run". The next good run takes them in again, because sources
list upcoming events until they are over. A halt can leave the public list
*stale*: new events are missing until a good run. It cannot leave it *wrong*:
past events drop off by themselves (`listing()` in `server.py`).

**The manual switch** is checked by `run.py` before any command in `GATED`
(`run.py:415`, `:573`): `probe`, `enrich`, `dedupe`, `match`, `all`, `stress` and
`eval`. These are all the commands that crawl, call a model or publish. They exit
with 5 before touching anything. `serve` and `mcp` keep serving the last published
set read-only. Admin corrections stay possible, because they are a person at the
keyboard, not autonomous operation. A run that is already in progress is not
interrupted (use Ctrl+C).

Measured on the 2026-11-30 data (**local** `out/run.json` "safety"):
- items per source: Hamar 30, Ticketmaster 0, Kulturradar 345;
- 60 items reached;
- suspect share 0.0 and failed share 0.0 (mock model);
- coverage 1.0.

So nothing trips.

Demo of the manual switch:

```
$ echo "demo: manual stop by the operator" > STOP
$ python run.py all --offline --mock
REFUSED (kill switch): stop file STOP exists (demo: manual stop by the operator). Autonomous operation is off: nothing was crawled, sent to a model or published; serve/mcp keep the last published set. See docs/safe-operation.md to re-enable.
$ echo $?
5
```

## Abandonment criterion

Autonomous operation is **given up and returned to manual** when either of these
happens:

1. **3 halted enrich runs in a row** (`abandon_after_halts: 3`). Then the third
   halted run writes `STOP` itself, with the reasons in the file. The write happens
   in `safety.gate` *before* the run, marked `abandoned`, is committed. If the file
   cannot be written:
   - the run is stored with `abandoned: false` and `abandon_error`;
   - the command prints `ABANDON FAILED ... Autonomous operation is NOT switched off`
     and exits **6**;
   - the streak keeps counting, so the next halt tries again.

   The reverse case: `STOP` is written, but storing the run then fails (e.g. the
   no-loss audit raises, or the commit fails), so the run is rolled back. `STOP`
   stays and a note says so. This errs on the safe side: operation is off. But the
   streak in the database is one short of the real number of halts.

   A `STOP` path that exists but is not a file (e.g. a directory) also refuses.
   An abandonment cannot write over it and fails with exit 6.
2. **A real-model `python run.py eval` with mean category accuracy below 0.80, or
   with no category judged at all** (model unreachable or every reply failed). 0.80
   is the threshold of the labelled set (`fixtures/eval/cases.json`
   `category_threshold`, justified there). Then `run.py eval` writes `STOP`
   (`safety.abandon_on_eval`) and says which of the two cases it was. The last real
   eval measured 0.907 / 0.907 / 0.884 (`docs/eval/eval_real_x3_fixed.txt`).

A third trigger is a written rule, not code: if a published event is found to carry
injected content or personal data, or a source's robots.txt or terms stop allowing
us, the operator creates `STOP` by hand.

**When the halt streak restarts.** `safety.consecutive_halts` counts halted runs
back to the last good run, or to the run whose halt wrote `STOP` (`abandoned`).
- **After a halt-streak abandonment, re-enabling restarts it.** No gated command
  can run while `STOP` exists, so a run after the abandoning one can only exist
  because a person removed `STOP` in between. The first halt after re-enabling is
  1 of 3, not 4.
- **A `STOP` from anywhere else does *not* restart it.** That covers a `STOP` from
  a sub-0.80 eval, one created by a person, and `safety.halt: true`. These leave
  no trace in the database. If two halts came before such a stop, the first halt
  after re-enabling is the 3rd and abandons again. This is deliberate: those stops
  say nothing about whether the pipeline's own runs recovered.
- **A good run always resets the streak.**

`checks/check_safe_ops.py` pins both cases.

### Re-enabling (manual only)

While `STOP` exists (or `halt: true`), every gated command refuses, including
`all` and `eval`. The two switches are separate. After an abandonment only
deleting `STOP` re-enables; `safety.halt: false` only undoes a manual
`halt: true`. So the order is:

1. **Find the cause.** Use the `STOP` file text, `runs.meta["halt"]` of the halted
   runs (the admin page shows the newest), and the console output. Fix it: code,
   config, model, or `--accept-drop` for a real drop.
2. **Delete `STOP`.** If you had switched off by hand with `halt: true`, set it
   back to `false` as well.
3. **Verify without publishing** with a real `python run.py eval`. It runs enrich →
   dedupe → match on the labelled set in an in-memory SQLite database
   (`harness/evaluation.py:118`, `db.connect(":memory:")`). It writes only
   `out/eval/`, and never touches `out/events.db` or the published set. It must
   report category ≥ 0.80. Below that, it re-creates `STOP` itself.
   `python checks/check_safe_ops.py` (offline, temp dir) can be run too.
4. **If verification fails, re-create `STOP`** (`echo "verification failed: ..." > STOP`)
   and go back to step 1.
5. **Only then run one real publishing run**: `python run.py all` (live probe,
   real model, no `--mock`), and watch that it exits 0.

**Do not re-enable production with a mock run.** `run.py all --offline --mock` is
a test of the code, not of the service. It publishes the mock's summaries
("A concert." and the like) as the live set, becomes the `source_drop` baseline,
and resets the halt streak. On the production database, use it only when a mock
set going live is acceptable, as in the class demo.

## Regression check

`checks/check_safe_ops.py` (in `DB_CHECKS`, so `run.py all` runs it) works offline
with a mock model. It runs `run.main()` in-process against a scratch database and
a scratch `probe_meta.json`. The out/ and archive/ writers are replaced by
recorders, and in the manual-switch part every command function is a sentinel.
So even a regressed gate cannot write anything real, and `all` cannot recurse into
the check. It also confirms that `out/events.db` and `archive/` are unchanged.

It covers:
- **Conditions:** each of the four tripped with synthetic input. Each must exit 4,
  record the halt, write nothing to out/, and store every upcoming input (the
  expected count is recomputed from the fixtures). The published run and its rows
  must be unchanged with 0 lost, and dedupe/match input must stay on the last good
  run.
- **Abandonment:**
  - an unwritable stop file gives exit 6, is not marked abandoned, and the next
    halt abandons;
  - after the stop file is written, `enrich` refuses (5);
  - after re-enabling, the streak restarts at 1;
  - a manual `STOP` does not restart it;
  - a sub-0.80 eval and a nothing-judged eval each write `STOP` with the right
    reason.
- **source_drop edge cases:**
  - no baseline;
  - the `min_source_baseline` and `min_share_items` floors;
  - a smaller cap is not judged, while a bigger cap and an unknown cap are judged;
  - after a capped good run, the next full probe is compared with the last full run;
  - a stale or malformed `probe_meta.json` is judged;
  - `--accept-drop` needs a reason, is logged with `applied` true/false, and makes
    the new count the baseline.
- **Probe archiving:** `run.cmd_probe` is run in a temp folder with fake sources,
  and the archived `probe_meta.json` must be byte-identical to the original, also
  when the original is malformed.
- **Counting:** the expected count of stored inputs uses the check's own date
  comparison, not the pipeline's `is_past`.
- **Manual switch:** all 7 gated commands refuse with exit 5 under `halt: true`
  and under the stop file, and their command functions never run.
- **Secrets:** the hygiene checks listed above.

The human review of suspects has its own check, `checks/check_suspect_review.py`
(also in `DB_CHECKS`, scratch databases only). It covers:
- approve publishes without summaries and merges with a copy from another source;
- hold keeps the event hidden, and revoke restores pending;
- a changed text makes the approval inactive and hides the event again;
- refusals: an enriched or budget-held event, an unknown id, a stale or missing hash,
  and a second decision on the same event;
- held-before texts (with or without a decision) are not resent to the model;
- reviewed copies are left out of both sides of `suspect_share` (10 + 20 + 3
  still trips);
- the raw-text binding: the chat-token, delimiter-tag, fullwidth and zero-width
  title variants each void an approval end to end, and changes in every other field
  or in the markers change the hash;
- the approved copy stays without AI summaries when it is kept over a merged
  enriched copy;
- overrides and `admin_log` are never deleted or rewritten;
- after every step, the audit reports 0 lost and `check_db_match` + `check_db_dedupe`
  pass.

The database comparison is size + mtime of `events.db` and its WAL. If `serve` is
running and someone logs in or corrects something on `/admin` during the check,
it fails spuriously; re-run it.

## Honest limits

- **No scheduled run exists yet** (no Task Scheduler, cron or CI in the repository).
  What runs on its own today is `run.py all` end to end once started, and
  `serve`/`mcp` serving without a person. The kill switch is built so that a
  scheduler can be added without new safety code. A scheduler should treat
  exit 4/5/6 as "stop and notify". Exit 6 means the stop file could not be written,
  so the scheduler itself must stop.
- The coding agent's deny rules apply to its tools, not to what a program does.
  `Bash(python *)` is allowed, so a Python one-liner could read `.env` or write
  `eval/`. That is held only by CLAUDE.md, the agent briefs and the independent `qa`
  review. `qa` is read-only by instruction: it has no Edit/Write tool, but it has Bash.
- A hand edit of `fixtures/probe_meta.json` (a smaller `max_pages` with a matching
  `items`) silently excuses a drop. The file is a trusted, local input from our own
  probe (gitignored), and `--accept-drop` is the logged way to accept a drop. Edits are
  visible only in the `archive/` copies (local).
- The source-drop check needs a baseline from a run made with this code. The
  first such run is not judged. The `--max-pages` of fixtures probed before
  `fixtures/probe_meta.json` existed is assumed to be 30.
- Nobody is notified on a halt, except the exit code, the console and the admin
  page.
- The demo admin credentials are in `config/web.yaml` (see Secrets).
- Git commit metadata carries the author's identity. That is not a secret and is
  outside the scan.
