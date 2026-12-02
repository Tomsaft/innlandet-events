# Innlandet Events

A small agentic harness that collects public event listings in Innlandet
(starting with Hamar), normalises them with an LLM, removes duplicates, and
produces short English/Norwegian summaries for youth (13–21) and pensioners
(67+) in Innlandet. (The model also writes a German summary, `summary_de`; `/api/events`
returns it, the page shows NO/EN only.) Course project for KIUA-2003, University of Inland Norway.

Each stage writes a file and has an independent check that exits 0 (PASS)
or 1 (FAIL): the course checks in `eval/` read the JSON exports, and our own
checks in `checks/` read the SQLite store. On top of the pipeline there is an
evaluation harness on a labelled test set, two stress tests (prompt injection,
Entur/MET failure) and a kill switch; see
[Evaluation and stress tests](#evaluation-and-stress-tests) and
[Safe operation](#safe-operation).

## Run it (no model, no API key)

Needs Python 3.14 (the tested version). Run from the repository root. These
commands call the venv's Python directly, so you do not need to activate it.
`pip install` and `serve` use the network; the run, eval and stress commands
work offline.

```powershell
# Windows (PowerShell)
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

```bash
# macOS / Linux
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

On macOS / Linux, use `.venv/bin/python` in place of `.venv\Scripts\python`
in the commands below.

```powershell
.venv\Scripts\python run.py all --offline --mock   # normal run: whole chain + all checks, ends with "13/13 checks passed"
.venv\Scripts\python run.py eval --mock            # evaluation run on the labelled test set; reports "mechanical failures 0"
.venv\Scripts\python run.py stress --mock          # stress test 1: prompt injection (30 cases); expect 29/30 PASS, 1 documented known gap
.venv\Scripts\python run.py stress --deps          # stress test 2: Entur / MET outages and bad answers; expect 70/70 PASS
.venv\Scripts\python run.py serve                  # web page: http://127.0.0.1:8000 and /admin (demo login admin / 123)
```

- The known gap in stress test 1 is the `subtle_false_fact` case (a false
  "free entry" line with no injection markers); see
  [`docs/stress-injection.md`](docs/stress-injection.md).
- `CRAWLER_CONTACT` is optional for `serve`: without it the page runs and
  only the weather (MET Norway) is off.
- With `--mock` the model is a mock client with one fixed reply, so on the
  page every enriched event has category `concert` and the summaries "Mock
  summary." / "Mock sammendrag.", not real model output. Real summaries need
  Ollama; see [Real model run](#real-model-run).
- Expected output in detail: [Quick start](#quick-start-reproduce-the-run-no-network-no-model).
  Real-model eval and stress runs:
  [Evaluation and stress tests](#evaluation-and-stress-tests).

```
hamar.kommune.no ──probe──▶ fixtures/hamar_kommune.json ──enrich (LLM)──▶ out/events.json ──dedupe──▶ out/events_deduped.json
   (sitemap + event pages)     fixtures/raw/*.html                         out/run.json                 out/dedupe.json
                                     │                                          │                               │
                             eval/check_probe.py                       eval/check_enrich.py            eval/check_dedupe.py
```

| Stage | Command | Reads | Writes | Check |
|---|---|---|---|---|
| 1. Probe | `python run.py probe` | hamar.kommune.no (live) | `fixtures/hamar_kommune.json`, `fixtures/raw/*.html` | `eval/check_probe.py` |
| 2. Enrich | `python run.py enrich` | fixtures (offline) | `out/events.db` (enrich run), exports `out/events.json`, `out/run.json` | `eval/check_enrich.py` |
| 3. Dedupe | `python run.py dedupe` | `out/events.db` | `out/events.db` (dedupe run), exports `out/events_deduped.json`, `out/dedupe.json` | `eval/check_dedupe.py` |
| 4. Match | `python run.py match` | `out/events.db` (all sources) | `out/events.db` (match run), exports `out/events_matched.json`, `out/match.json` | `checks/check_db_match.py` |

Ticketmaster (second source, optional) runs beside this chain: `probe` also
writes `fixtures/ticketmaster.json`, `enrich` also writes
`out/events_ticketmaster.json`, and `match` merges it in. `out/events.json`
stays Hamar-only, so the `eval/` checks are unchanged. See
[Ticketmaster source](#ticketmaster-source). Kulturradar (third source, an
aggregator) works the same way with `fixtures/kulturradar.json` and
`out/events_kulturradar.json`; see [Kulturradar source](#kulturradar-source).

### Match stage (fuzzy duplicates)

Dedupe only merges exact keys (normalised title + UTC start + venue). With
more sources the same event is listed slightly differently, so `match`
(`harness/stages/match.py`, pure code, no LLM) merges near-duplicates.
Titles and venues are compared after casefolding, æ/ø/å → ae/o/a, accent
and punctuation stripping, and (titles only) dropping years (19xx/20xx) and
filler words (`avlyst`, `utsatt`, `konsert`, `velkommen til`, `cancelled`).
Two events are only ever merged when they are on the same Oslo calendar
day. Then one of four rules (or the doors fallback, rule 5) must fire; `out/match.json` names it for every
merge (`rule`, plus the sub-rules and scores) and counts them in
`merged_by_rule`:

1. **`url_identity`:** a link of one event (`source_url`, or the aggregator's
   `original_url` ticket/source link) equals a link of the other, after
   normalising (no scheme, lowercase host without `www.` or a default port,
   no trailing slash, fragment, `utm_*` or `apikey`; any Ticketmaster
   subdomain becomes `ticketmaster.<tld>` and event links are reduced to
   their id). Starts must be at most 60 min apart (or a time unknown), so two
   showings sharing one series ticket page stay apart. The titles must share
   a significant token (or pass a title rule), except for a Ticketmaster
   `/event/<id>` link, where titles may differ completely. A link that two
   events of the same source share on the same day, and a bare home page (no
   path and no query), never count.
2. **`base`** (any two events, also from the same source), all three hold:
   - **Time:** starts at most 30 min apart (two showings at 15:00 and 18:00
     stay separate). If either start time is unknown (midnight, date-only
     listing), the same day is enough.
   - **Title:** token-set Jaccard ≥ 0.6, or difflib ratio ≥ 0.85, or one
     title contains the other as a whole phrase of at least 2 words.
   - **Venue:** compatible (below), or same municipality and title ratio ≥ 0.95.
3. **`same_source_exact`** (same source, narrow): starts exactly equal (both
   times known), equal non-empty venue keys, and the shorter title's
   significant tokens all appear in the longer title. This catches an
   aggregator importing one show twice ("Lørdagsbarn" vs "Lørdagsbarn: Jul
   med Prøysen", same hall, 13:00).
4. **`cross_source`** (only events from different sources), all three hold:
   - **Time:** starts at most 60 min apart, or a time unknown.
   - **Title** (stop words like `og`, `med`, `the` ignored): the shared
     tokens are ≥ 0.5 of the shorter title's tokens, or Jaccard ≥ 0.45; and
     either ≥ 2 shared *significant* tokens (4+ letters, not a generic event
     word such as `julekonsert`, `bingo`, `teater`, `innlandet`), or all
     significant tokens of the shorter title appear in the longer one.
   - **Venue:** compatible, but a missing venue together with an unknown
     time never passes. Same municipality is enough only when the base
     title rule holds and both start at the same time (±30 min), e.g.
     "Teater Innlandet scene" vs "Hamar Kulturhus" for one premiere.
5. **`doors_vs_show`** (a fallback pass after rules 1-4): one source lists
   the doors time, the other the show. Only between events that are still
   alone and match no other event of the day by rules 1-4, and only for a
   pair that is each other's one and only candidate, so it never takes a
   copy that has a real match and the input order does not matter. Both
   from different sources, both times known, at most 90 min apart, the base
   title rule, a named venue on both sides that is compatible without the
   same-municipality fallback, and a doors time **stated** in a text equal
   (±5 min) to the earlier copy's start: in the later (show) copy's text,
   or in the earlier copy's own text if that also names the later start
   ("Dørene åpner 17.30, konserten starter 19.00."). The time after the
   phrase is parsed: `Dørene åpner 18.30`, `dørene åpner kl. 18:30`,
   `Døråpning: 18.30`, `doors open 6.30 pm`, `Doors: 18:30`, `Einlass
   18:30`. No stated time, or another time, never merges: a second showing
   90 min later ("Dørene åpner 18.30." on the 19:00 show, another listing
   at 20:30) stays its own event. ("Ingen innslipp etter ..." is no doors
   time.) Known limit: a doors time that happens to equal another showing's
   start still merges (Hamar lists only the 19:30 show, "Dørene åpner
   18.00.", Kulturradar only an 18:00 show of the same title): unlikely,
   since each source must list only one of the two showings, but the 18:00
   show is then hidden; the admin can split it (docs/evaluation.md, Known
   limits).

**Venue compatible** means: one venue missing, or difflib ratio ≥ 0.8, or
one contains the other as whole words, or they are the same after *venue
keys*: optional `match.venue_aliases` (in `config/pipeline.yaml`) applied,
then town names, `kulturhus`/`kulturhuset`/`scene`/`scenen`/`salen`/`storsalen`
and punctuation stripped ("Hamar Teater, Teatersalen" → "teater teatersalen").

The same-source thresholds are unchanged, so the looser cross-source rule
never merges two different events from one source. **Near misses:**
`near_misses` in `out/match.json` lists same-day pairs of different origins
that were kept apart although a title score was within 0.15 below its
threshold, or whose titles matched but time, venue or complete linkage (next
paragraph) kept them apart, so the thresholds can be tuned.

An event joins a group only if it matches every copy already in it, so
chains (A like B, B like C) do not merge A with C. Some order dependence
remains: an event that fits two groups joins the first one, so a different
input order can split a borderline group differently. Starts without an
offset are read as Oslo time; unparsable starts pass through unmatched
(`skipped` in the report).

The kept copy comes from the most original source (`match.source_priority`
in `config/pipeline.yaml`, else input order). Its empty fields (venue,
summaries, municipality, original_url) are filled from the dropped copy; nothing it has is
overwritten, except: if the copies disagree on `cancelled` the event is
marked cancelled (flagged `cancelled_conflict`).

**Published start and end** when copies disagree: the most specific
consistent information wins, and otherwise the kept copy's. Start: the kept
copy's, except that a doors time never wins over the show time (a kept
doors listing publishes the show copy's start and end) and a date-only
start gives way to the first copy with a known time. End: the start copy's;
if it has none, the first copy (kept one first) whose end is after the
published start (an end before that start is dropped); an end equal to the
start counts as none, and a date-only
copy's 23:59:59 counts only when it is on a later day (a multi-day
listing). An event lasting several days is never shortened: if any copy
ends on a later day than the start, the latest such end is published (a
one-day and a three-day listing of a fair show all three days). A same-day
span can shrink: when copies end at different times on the start day, the
start copy's end (or, if it has none, the first copy's with an end after
the start) is kept, even if another copy ends later that day. Where two known values disagree (another
start, e.g. doors vs show, or another end), the merge entry in
`out/match.json` and in the admin decisions gets `time_conflict`, e.g.
`{"start": ["2026-12-18T19:00:00+01:00", "2026-12-18T17:30:00+01:00"]}`
(published value first, then the other: the dropped copy's, or the kept
copy's own value on the entry of the copy that replaced it). `end_taken_from_dropped`
/ `time_taken_from_dropped` mark where a value came from. Every event gets `also_listed_at`: all source URLs of the
listing, its own first. `out/match.json` records each merge (kept, dropped,
scores, fired rules) plus input/output/removed counts.

The fixtures are committed, so you can reproduce stages 2 and 3 without
network access and, with `--mock`, without a model.

## Requirements

- Python 3.14
- For real model runs: [Ollama](https://ollama.com) running locally with the
  model from `config/pipeline.yaml` (default `qwen2.5:3b`)
- For live probing only: network access and a contact address (see
  [Live probe](#live-probe-refreshes-the-fixtures))

## Setup

Run every command from the repository root; paths are relative to it.

Windows (PowerShell):

```powershell
py -3.14 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell blocks `Activate.ps1` (execution policy), skip it and call
`.venv\Scripts\python` directly, as in [Run it](#run-it-no-model-no-api-key).

macOS / Linux:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Database: SQLite, nothing to install.** The pipeline's working data lives
in `out/events.db` (Python's built-in `sqlite3`; created on first run). It is
the source of truth after `enrich`: every event that enters dedupe/match per
run, every merge/near-miss/skipped decision, the published list the web page
and MCP server read, and the admin overrides and log. Nothing in it is ever
deleted. The JSON files in `out/` are still written as exports (the `eval/`
checks read them). All SQL is in `harness/db.py` and kept plain, so moving to
MySQL later is a change to that one file (driver, `?` → `%s`, id columns).
To look inside: `python -c "import sqlite3; print(sqlite3.connect('out/events.db').execute('select * from runs').fetchall())"`.

## Quick start: reproduce the run (no network, no model)

One command runs the whole chain (probe → enrich → dedupe → match → every
check, including the offline evaluation, stress and safe-operation checks)
and exits 0 only if all checks pass:

```powershell
python run.py all --offline --mock
```

Expected (numbers depend on today's date): enrich prints
`N events, {...}, stopped: max_turns` and
`not enriched (budget stop), per source: {'kulturradar': ...}` (the Budget of
60 turns reaches Hamar and the first Kulturradar items; the rest are stored
as not enriched), then `N in, N out, 0 removed` from dedupe, `N in, M out,
K merged` from match (on 2026-11-30, local run, not committed: 60 in, 59 out, 1 merged), `PASS` for
each check and `13/13 checks passed`. Note that this publishes the mock run as the live
list for the web page.

The same steps one at a time:

```powershell
python run.py enrich --mock
python run.py dedupe
python run.py match
python eval/check_probe.py
python eval/check_enrich.py
python eval/check_dedupe.py
```

Without `--offline`, `all` probes the live source first (needs
`CRAWLER_CONTACT`); without `--mock` it uses the real model. The number of
events and the `past` count depend on today's date, because events that have
already ended are filtered out.

## Real model run

```powershell
ollama pull qwen2.5:3b        # once
python run.py enrich          # Ollama must be running on localhost:11434
python eval/check_enrich.py
```

All three sources share one Budget, so a real run enriches about the first
60 upcoming items (Hamar first) and takes a few minutes on a laptop (about
4 s per model call measured; the budget stops it after 15 minutes at most).
Use
`--limit N` to enrich at most N events per source. Every model call is bounded by
`Budget` (`harness/budget.py`), with limits set in `config/pipeline.yaml`
(`max_turns`, `max_tokens`, `max_seconds`). `out/run.json` records which limit
stopped the run (`stop_reason`) and, when the Budget stopped it, how many
upcoming items per source were not enriched (`stats.not_enriched_budget`;
`enrich` prints the same).

## Evaluation and stress tests

These never write `out/events.db`: they run the real stage code on a fixed
test set with a fixed reference time. The eval uses an in-memory database;
every model call is under `Budget` (the `--deps` test calls no model). Results go to `out/eval/` or `out/stress/` (older ones archived);
the committed evidence is in `docs/eval/` and `docs/stress/`.

```powershell
# Evaluation harness: 69 labelled cases (47 + 22 time-variant duplicates)
python run.py eval --mock            # deterministic, seconds
python run.py eval                   # real model (Ollama); add --repeat 3 for model variance
python run.py eval --judge           # LLM-as-judge on the latest real run (--judge-model NAME)

# Stress test 1: prompt injection in source text (30 cases)
python run.py stress --mock          # add --no-guard to see the unprotected baseline
python run.py stress                 # real model; --no-detector for the ablation

# Stress test 2: Entur / MET outages, rate limits, bad answers (70 cases, no network)
python run.py stress --deps          # add --no-repair for the original behaviour
```

The test sets are `fixtures/eval/cases.json`, `fixtures/stress/injection.json`
and `fixtures/stress/dependency.json`. The offline regression checks
(`checks/check_eval.py`, `check_eval_fixes.py`, `check_stress_injection.py`,
`check_stress_deps.py`) run inside `python run.py all`, so every change is
re-verified against all of them. Method, results and known limits:
[`docs/evaluation.md`](docs/evaluation.md),
[`docs/stress-injection.md`](docs/stress-injection.md),
[`docs/stress-deps.md`](docs/stress-deps.md). A real `eval` with category
accuracy below 0.80 switches autonomous operation off (see
[Safe operation](#safe-operation)).

## Live probe (refreshes the fixtures)

Only needed if you want fresh data. The crawler identifies itself with a
contact address, waits at least 5 s between requests (robots.txt
`Crawl-delay`), and stops on HTTP 403/429/503.

**Terms (hamar.kommune.no):** we found no stated reuse terms for the
calendar, and no lecturer answered our question about it, so this is our own
judgement. robots.txt sets `Crawl-delay: 5`, disallows `/sok/` and blocks
the AI crawler ClaudeBot. Our crawler is not ClaudeBot: it has
its own User-Agent with a contact address, keeps the delay and never requests
`/sok/`. It does feed a language model, so we treat this as a borderline case
and publish only event facts, our own short summaries and a link to the
original listing, never the page text.

```powershell
$env:CRAWLER_CONTACT = "your.name@example.com"
python run.py probe --max-pages 30
python eval/check_probe.py
```

```bash
CRAWLER_CONTACT="your.name@example.com" python run.py probe --max-pages 30
```

30 pages take about 3 minutes. `python run.py probe --offline` re-reads the
committed fixtures without any network access. A live probe also records its
`--max-pages` per source in `fixtures/probe_meta.json`, so the kill switch
does not mistake a smaller crawl for a broken source.

## Ticketmaster source

Adds ticketed events (concerts, shows, sport) from all of Innlandet, not
just hamar.kommune.no. It uses only the official
[Discovery API v2](https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/)
(`app.ticketmaster.com/discovery/v2/events.json`); ticketmaster.no is never
scraped, as their terms forbid it.

1. Get a free key: go to developer.ticketmaster.com, register, open your
   app under "My Apps" and copy the **Consumer Key**.
2. Set it for the current shell only and probe:

```powershell
$env:TICKETMASTER_API_KEY = "..."
$env:CRAWLER_CONTACT = "your.name@example.com"
python run.py probe
python run.py enrich --mock      # or without --mock for the real model
python run.py dedupe
python run.py match
```

- **The key is never stored.** It is read from `TICKETMASTER_API_KEY`, sent
  only on the request, kept out of error messages, and `apikey` is stripped
  from every saved link. Without the key, `probe` prints one line
  (`ticketmaster: TICKETMASTER_API_KEY is not set, skipping`) and everything
  else works as before; without `fixtures/ticketmaster.json`, the offline
  run simply has no Ticketmaster events.
- **Coverage:** one `geoPoint` (geohash) + 40 km radius query per town in
  `ticketmaster.points` in `config/pipeline.yaml` (Hamar, Lillehammer,
  Gjøvik, Elverum, Kongsvinger, Otta, Fagernes, Tynset, Trysil, Lom,
  Beitostølen), with `countryCode=NO`, from the start of today (Oslo),
  sorted by date. Results are merged and de-duplicated by Ticketmaster event
  id; cancelled events are skipped. Only venues in Innlandet are kept
  (`require_state: Innlandet`, old names in `state_aliases`); a venue without
  a state is kept if its postal code is in Innlandet. An event whose venue
  has no city gets the town of the query point. A bad event or a bad config
  point is skipped with a warning; any Ticketmaster failure leaves the Hamar
  run untouched.
- **Rate limits:** the API allows 5 requests/s and 5000/day. We wait
  `request_delay_seconds` (0.25 s) between calls and fetch at most
  `--max-pages` pages of `page_size` (50) per town.
- **Privacy:** performers (`_embedded.attractions`), promoters, the free
  text (`info`, `pleaseNote`) and other person fields are never kept. The
  description given to the LLM is only the event name, the Ticketmaster
  category (segment / genre / subgenre) and the venue; it never reaches the
  browser.
- **Attribution:** every Ticketmaster event links to its public
  ticketmaster.no page (`source_url`), shown as "more info" on the page.
- The same `enrich` function and the same `Budget` handle both sources
  (Hamar first). `match` exact-dedupes the Ticketmaster file, then merges it
  with Hamar; `match.source_priority` keeps the hamar.kommune.no copy of an
  event listed in both, with the Ticketmaster link in `also_listed_at`.

## Kulturradar source

[kulturradar.no](https://kulturradar.no) is an event aggregator for
Innlandet (cities: hamar, ringsaker, lillehammer, gjovik, gudbrandsdalen,
osterdalen, valdres). It overlaps heavily with hamar.kommune.no and
Ticketmaster, so it is the **least original** source:
`match.source_priority` is `[hamar_kommune, ticketmaster, kulturradar]`. When
an event is also listed elsewhere, the Kulturradar copy is dropped and its
link kept in `also_listed_at`.

```powershell
$env:CRAWLER_CONTACT = "your.name@example.com"
python run.py probe --max-pages 3     # sitemap + city pages (also probes Hamar)
```

- **robots.txt** (checked 2026-11-18): `Allow: /`, `Disallow: /api/`,
  `/arrangor`, `/admin`; no crawl-delay. The crawler **never** requests
  `/api/` (not even the `/api/out/…` ticket redirects the site's own links
  use), `/arrangor` (organiser pages) or `/admin`. robots.txt is read once
  per run (`urllib.robotparser`; Disallow lines are checked before Allow
  lines, because the parser applies the first match and the file starts
  with `Allow: /`). Every URL must pass both that check and a hard-coded
  deny list for those three paths, and must be https on kulturradar.no.
  Redirects are not followed automatically: each `Location` goes back
  through the same checks and delay, at most 3 hops.
- **Politeness:** one request at a time, at least 3 s apart
  (`kulturradar.request_delay_seconds`, which cannot be set lower), the same
  User-Agent with `CRAWLER_CONTACT` as hamar.kommune.no, and a stop on HTTP
  403/429/503. `--max-pages` caps the sitemap and city page requests
  (robots.txt and redirect hops are not counted).
- **What is fetched:** the sitemap once (to get each event's exact URL),
  then city pages (`/city/<city>`). The site is Next.js (App Router) with no
  JSON-LD on city pages: the event list is in the RSC payload
  (`self.__next_f.push(...)` chunks) under `eventsFromPrisma`, and series
  are under `metaEventsFromPrisma` (e.g. Juleteatret, one sub-event per
  show). One city page carries the listings for the whole region, so the
  crawl stops at the first city page that adds nothing new (in practice
  after 2 city pages, 3 requests in total).
- **What is parsed:** title, start (UTC in the payload, stored with the Oslo
  offset), venue name, venue street address, city (as municipality), the
  event's own kulturradar URL (`/event/<slug>-<id>`, from the sitemap), and
  the original source/ticket link as `original_url` (tracking parameters
  removed; Facebook/Instagram links dropped, as they can be personal
  profiles). Unpublished and cancelled listings are skipped. The free-text
  description and the subtitle are **never** read (they name performers
  and contacts), nor are creator ids or organiser fields. The description
  given to the LLM is only the title, category and venue. `original_url` is
  used for matching only and is not sent to the browser.
- **Terms:** no explicit terms of use were found on the site; `/about` says
  they collect no personal data. We only read public pages that robots.txt
  allows, at a low rate. Check again before wider use.
- **Fragile:** the parser depends on the RSC keys `eventsFromPrisma` and
  `metaEventsFromPrisma`. If the site changes them, the probe finds no
  events, prints one line and keeps the old fixture instead of writing an
  empty one.
- **Enrich:** all three sources go through one `enrich` call with one
  `Budget`: Hamar first, then Ticketmaster, then Kulturradar, so a budget
  stop costs the least original listings first. With the default
  `budget.max_turns: 60`, only the Kulturradar events left after Hamar's
  (about 37 on 2026-11-30, soonest first) get enriched; the rest are counted in
  `stats.not_enriched_budget` in `out/run.json`.
- **Series:** Kulturradar lists a series (Juleteatret) as one event per
  show, while hamar.kommune.no lists it once (the next date, with the other
  dates in its schedule). Only the show on the same day as the Hamar record
  merges; the other shows stay as their own events.

## Demo web page: Beveg (events + travel + weather)

*Beveg* is a small local web app on top of the pipeline output, made for
youth (13–21) and pensioners (67+). It follows a guided "three taps" flow:
what do you feel like, then when, then a short list. Each event page answers
what, when and where, gives the weather at the venue (Yr / MET Norway) and the
public-transport trip there (Entur). It can read aloud, share a link and
download a calendar file. You can also ask by voice or text, and the language
(NO/EN) and text size can be changed. Nothing the user picks is stored.
Run the pipeline first so `out/` exists.

```powershell
$env:CRAWLER_CONTACT = "your.name@example.com"   # optional: only for the weather (MET Norway needs contact info)
python run.py serve                                # http://127.0.0.1:8000
```

`CRAWLER_CONTACT` is only needed for the weather. Without it the page,
travel (Entur) and admin work as usual; `serve` prints a note, and the event
page's weather box shows the server's "Weather is off: set CRAWLER_CONTACT
..." message (in Norwegian, a "not available" line plus that detail) with a
Retry button.

- Reads the latest published list from `out/events.db` (the newest
  dedupe/match/admin re-run that is newer than the last `enrich` run the
  kill switch did not halt, so a halted run leaves the old list live) and
  `fixtures/hamar_kommune.json` / `fixtures/ticketmaster.json` (venue
  addresses). The public pages write nothing; only the admin API below writes
  (to the database). After `python run.py enrich` alone the page shows
  "No events yet" until `dedupe`/`match` (or `all`) has run, so it never
  serves a list built from an older input.
- Starting points: fixed buttons (Hamar stasjon, the campus, Oslo S, Oslo
  lufthavn; set in `config/web.yaml`) or any stop/address via Entur search.
  Trips arrive 10 minutes before the event starts; return trips (venue back
  to the starting point) leave 10 minutes after it ends (`return_minutes_after`;
  the end is guessed as start + 2 h when unknown, marked `time_guessed`).
  API: `/api/event/<id>/trips?id=&name=&lat=&lon=&dir=out|return` (default
  `out`; any other value gives 400). The reply has `direction` and either
  `arrive_by` (out) or `depart_after` (return), plus `time_guessed`, `venue`
  and `trips`.
- Weather is shown when the event is inside MET's forecast (about 10 days),
  with a certainty marker (our own rule of thumb, see `docs/plan.md`).
- Entur and Yr can each be switched off in `config/web.yaml`; the events
  still show, marked "travel info unavailable" / "no forecast".
- When Entur or MET fails, the page says so ("Weather unavailable: …"):
  answers are checked before use, the last good forecast is shown for up to
  6 h marked as stale, and a circuit breaker per endpoint (Entur place search,
  Entur journey planner, MET) stops calling it for a while after 3 faults in
  a row, or at once on a 429 or a 503 with Retry-After. The admin page shows
  each one as OK, paused or testing. Details: `docs/stress-deps.md`.
- Search understands town names: `/api/config` serves a town → kommune map
  (`config/municipalities.yaml`), so "Moelv" finds Ringsaker events.
- Deep link for presenting: `http://127.0.0.1:8000/#e=<event id>&o=<origin id>`
  (event ids come from `/api/events`). Add `&sky=rain` (or `clear`, `partly`,
  `cloudy`, `fog`, `snow`, `sleet`, `thunder`, `night`) to force the weather
  backdrop, e.g. to show the rain effect on a sunny day.
- Animations are turned off for users who ask their system for reduced motion.
- Descriptions are not sent to the browser (they can name contact people);
  the user's starting point is not logged or stored.

### Admin page (review dedupe/match decisions)

`http://127.0.0.1:8000/admin` lists every merge, near miss and skipped event
of the latest run and lets an admin correct them. **Demo / proof of concept
only:** the login is `admin` / `123` (`config/web.yaml`, `admin:`), sessions
are kept in memory (8 h, cookie `admin_session`, HttpOnly, SameSite=Strict).

- Overrides: `split` (never merge a and b, also not through other copies),
  `merge` (always merge b into a, rule `admin_merge`; a is kept), `prefer`
  (when a and b merge, keep a). Revoking only deactivates (never deleted).
  A correction that would change nothing is refused with the reason: a
  split of events that are neither merged nor a near miss, a prefer of
  events that are not merged or whose published copy would stay the same
  (e.g. a higher-priority source's copy is published), a merge that is
  already in place or that a split forbids (also through copies merged
  with a or b). Every new override (and every revoke) is dry-run first and
  refused if it would break another active override, e.g. "this would undo
  merge override #3 (A + B): revoke it first".
- When new data makes active overrides contradict each other (say a new
  enrich makes X match B while split(A, X) and merge(A, B) are active), the
  run does not fail and does not skip it silently: it records the override
  it could not honour in `runs.meta.conflicts`, `run.py` prints a WARNING,
  and the admin page shows it (`conflict` on the override, count
  `overrides_conflict`). Revoke one of the two to resolve it.
- After 10 failed logins in a minute the login answers 429 for the rest of
  the minute; failed logins are written to the log at most once a minute,
  with a count (attempts answered with 429 are not counted).
- Event ids are the first 10 hex digits of sha1(`source_url`|`start`); if
  two events of one run would get the same id, the later ones get `-2`,
  `-3` ... appended (not seen in the data so far). An
  override refers to those ids, so it stops matching when a later `enrich`
  gives the event another link or start time (or the event is gone or past).
  `/api/admin/overrides` then returns `a` / `b` as null and `"stale": true`;
  revoke it and create a new one on the current events.
- Each change re-runs dedupe + match on the latest stored `enrich` input (no
  model call) and the public list updates immediately. `run.py dedupe` and
  `match` apply the active overrides too. The exports
  `out/events_deduped.json` / `out/dedupe.json` stay the plain exact-key
  result that `eval/check_dedupe.py` checks; `out/events_matched.json` /
  `out/match.json` include the overrides.
- No event can vanish: after every run an audit checks that each input is
  published, merged (via a chain of decisions) into a published event, or
  recorded as not enriched (below). The stage prints `audit: 0 lost`;
  otherwise it fails (exit 2) and nothing is stored.
- Not enriched events: `enrich` stores every upcoming item (not past), also
  those the model did not enrich: not reached when the Budget stopped
  (`not_enriched_budget`, about 305 items on the offline mock run with
  `max_turns: 60`), two bad replies (`not_enriched_failed`), over `--limit`
  (`not_enriched_limit`), or held back as a possible prompt injection
  (`not_enriched_suspect`, see `docs/stress-injection.md`). The status is in
  `events.enrichment`.
  They keep title, start, end, venue, links, source and municipality, but
  have no summaries and category `""`; no extra model calls are made. They do
  not take part in dedupe/match and are not published: the public page and
  the MCP server do not show them (`show_unenriched: false` in
  `config/web.yaml` switches the page on later for budget/failed/limit;
  `suspect` items stay off the page even then). The admin page lists them
  (status `not_enriched`, `reason` budget/failed/limit/suspect, counted in the
  summary) and refuses corrections on them. An active override that touches
  an event which is not enriched in the latest run is not applied; the
  overrides list says so in `inactive_reason`. The JSON exports and
  `run.json` are unchanged (enriched events only). Past items are only
  counted (`stats.past`).
- An event whose start is missing or unparsable no longer crashes dedupe:
  it passes through unchanged (never dropped or merged by the exact key), is
  recorded as `skipped` with rule `unparsable_start` and the raw value (in
  dedupe and again in match), prints a one-line warning, and stays published
  (the public page leaves it out, since it has no date). `enrich` keeps
  it too (it counts as not past, with a warning). It is left out of the
  exports the `eval/` checks parse (`out/events.json`,
  `out/events_deduped.json`, `out/dedupe.json`) and counted in
  `run.json`/`runs.meta` stats as `unparsable_start_not_exported` (only
  when there is one). `eval/check_probe.py` still parses every start in
  the fixture, so a bad date there fails that check (by design: it checks
  the probed data).
- **Suspected prompt injections (human review).** Events the guard holds as
  `suspect` are stored but hidden until a person decides on `/admin`.
  **Approve** publishes the event without AI summaries (category `other`,
  marked `review.approved` in `/api/events`); it is then deduplicated and
  matched like any other event. **Keep hidden** records that it stays
  hidden. Each decision is bound to a hash of the raw source text: if a
  later probe changes the text, the decision stops applying and the event is
  hidden and awaiting review again. A text or event that was ever held is
  never sent to the model again, even after an edit; until a person decides
  on its current text it stays hidden and awaiting review. Suspects of a run the kill switch halted are listed
  for review too, so reviewing them is the way out of such a halt. Decisions
  are overrides like split/merge/prefer: the database is snapshotted first,
  every change is logged, nothing is deleted, and revoke is soft. Details:
  `docs/safe-operation.md`, "Review of suspects".
- Logins, logouts and override changes are logged in the database (never
  the password). Login/logout log rows are append-only and not snapshotted
  (a copy per failed login would let anyone fill `archive/`); every
  override change is. API: `/api/admin/{login,logout,me,summary,decisions,events,overrides,log}`.

## MCP server (Beveg for AI assistants)

`python run.py mcp` starts a read-only MCP (Model Context Protocol) server on
stdio, so assistants such as Claude Desktop can use Beveg. It reuses the demo
page's code and returns the same data as its API. Tools:

- `search_events`: upcoming events, filtered by `query`, `date_from`/`date_to`
  (YYYY-MM-DD), `category` and `limit` (default 10, max 50)
- `event_weather`: the Yr forecast at an event's venue (needs `CRAWLER_CONTACT`)
- `event_trips`: Entur trips to an event from a configured starting point
  (by name) or any stop/address; defaults to the first starting point;
  `direction` `out` (default) or `return` for the trip home
- `list_origins`: the configured starting points

Claude Desktop config (`claude_desktop_config.json`):

```json
{"mcpServers": {"beveg": {
  "command": "<path>\\.venv\\Scripts\\python.exe",
  "args": ["<path>\\run.py", "mcp"],
  "env": {"CRAWLER_CONTACT": "<contact>"}}}}
```

`<path>` is the folder of this repo (JSON needs each `\` doubled). Use full
paths: the client may start the server from any folder. The server then
runs from the repo folder, so `out/` is found, and a relative `--web-config`
(default `config/web.yaml`) is read from the repo folder too. The server
writes no files, makes no LLM calls, logs only to stderr (method and tool
names, never arguments) and never returns descriptions or person fields.

## SQLite checks (`checks/`) vs `eval/`

`eval/` holds the course acceptance checks; they read the JSON exports in
`out/` and are left unchanged. `checks/` holds our own checks: the database side
(below), plus the evaluation, stress-test and safe-operation checks, run after them by `python run.py all` (13 checks in total: the 3
in `eval/` and the 10 in `run.py`'s `DB_CHECKS`; the 3 database ones first,
the other 7 in the second table below):

| Check | What it asserts |
|---|---|
| `checks/check_db_enrich.py` | latest enrich run exists with model/temperature/budget/stats in `runs.meta`; every upcoming item of every source fixture is stored (enriched or not); enriched / not-enriched counts match the stats (per source, failed); Hamar events traceable to the fixture; no emails/phone numbers |
| `checks/check_db_dedupe.py` | synthetic dedupe boundary test; latest dedupe run: kept + dropped = input, each drop unique and traceable, `exact_key` drops have the same key, duplicate keys only where a split explains them, run counts, no PII |
| `checks/check_db_match.py` | latest match/admin re-run: every input published or merged into a published event (no cycles, nothing lost), no event dropped twice or both skipped and merged, applied split/merge overrides respected, `runs.lost = 0`, no PII; three-way accounting: published + merged + not enriched = input, and not-enriched events are never published or in a decision |

Each reads the database read-only with `sqlite3` directly (not
`harness/db.py`), so the database assertions do not trust the code they
check. Exception: the synthetic boundary test at the top of
`check_db_dedupe.py` calls the real `harness.stages.dedupe.dedupe()` (which
imports `harness.db`), as `eval/check_dedupe.py` does. A match/dedupe run
must be newer than the latest enrich run, its input data must equal that
run's, and dedupe's published data must equal its input. An applied
override that did not hold only passes if the run recorded it as a
conflict. The run must have applied exactly the overrides that were active
(per the `overrides` table) when it started; every merged decision needs a
known rule, details naming its kept/dropped events, and for `admin_merge`
an applied merge override; published rows keep their input's title, link,
source and start, and `also_listed_at` must list exactly the copies merged
into them. To check another
copy: `python checks/check_db_match.py path/to/copy.db` (or set
`EVENTS_DB`). The PII search ignores URLs (an id in a link path can look like
a phone number).

The other 7 checks in `DB_CHECKS` are offline and deterministic (mock model
or no model) and never open `out/events.db` (scratch or in-memory databases,
temporary directories, or no database at all):

| Check | What it asserts |
|---|---|
| `checks/check_stress_injection.py` | every case of `fixtures/stress/injection.json` passes with the guard on (0 lost); the guard is credited only where, unguarded, injected content was published; mock triggers survive input cleaning; no false positives on benign cases, real summaries or the source fixtures; suspects are never public, even with `show_unenriched` |
| `checks/check_suspect_review.py` | human review of suspected prompt injections: enrich stores suspects with origin, markers and text hash and holds reviewed/known texts without a model call; admin approve/hold/revoke on a scratch database (stale hash 409, approval inactive after the source text changes, audit 0 lost, the database checks pass, overrides and admin_log never deleted) |
| `checks/check_stress_deps.py` | every case of `fixtures/stress/dependency.json` passes with the repair through HTTP and MCP with the same answers; "unavailable" answers are clear and hold no URL; the `--no-repair` baseline still reproduces the original code; the Breaker's half-open and Retry-After behaviour; only valid NSR ids are sent to Entur |
| `checks/check_eval.py` | the labelled set `fixtures/eval/cases.json` is well formed and keeps its teeth; the real stages on it with the mock give 0 mechanical failures, 0 lost, pair precision and recall 1.0; mutated events fail the matching field; two runs give the same result |
| `checks/check_eval_fixes.py` | the four defects the evaluation found stay fixed: naive/date-only times (Oslo offsets, no crash), PII redaction (MUST_REDACT / MUST_KEEP), municipality mapping, cancellation phrases (strong count, benign ticket terms do not) |
| `checks/check_dupes_time.py` | duplicates with differing times on pure `match()` calls: `doors_vs_show` needs a stated doors time equal (±5 min) to the earlier start, and its near misses stay apart; the published start/end rules of `_resolve_time` (see "Match stage" above); the 3 h and next-day controls stay apart |
| `checks/check_safe_ops.py` | kill switch through `run.main()` on a scratch database: each halt condition exits 4, stores every input, writes nothing to `out/` and leaves the published set unchanged; abandonment and the stop file; `source_drop` edge cases; the manual switch refuses gated commands (exit 5); secrets hygiene (`.env` untracked, no key-like value in tracked files, `out/` or `archive/`) |

## Command reference

| Flag | Applies to | Effect |
|---|---|---|
| `--offline` | probe, all | Read `fixtures/` instead of fetching |
| `--max-pages N` | probe, all | Max pages to fetch (default 30): Hamar event pages, Kulturradar sitemap + city pages, Ticketmaster API pages per town |
| `--mock` | enrich, all, stress (not `--deps`), eval | Use the mock LLM client (fixed replies) |
| `--limit N` | enrich, all | Enrich at most N events per source |
| `--no-guard`, `--no-detector` | stress | Injection test without the repair, or without its detector layer |
| `--deps`, `--no-repair` | stress | Run the Entur/MET dependency test instead; without the repair |
| `--repeat N` | eval | Repeat the real eval N times (model variance) |
| `--judge`, `--judge-model NAME` | eval | LLM-as-judge for NO/EN summary agreement (default `llama3.2:3b`) |
| `--accept-drop SOURCE` + `--accept-reason TEXT` | enrich, all | A person accepts a real drop in a source's item count (kill switch `source_drop`); logged in the run |
| `--config PATH` | probe, enrich, match, all, stress, eval, serve | Pipeline config (default `config/pipeline.yaml`); dedupe reads only its kill-switch settings; not used by mcp |
| `--web-config PATH` | serve, mcp | Demo page config (default `config/web.yaml`) |
| `--host`, `--port` | serve | Address to serve on (default `127.0.0.1:8000`) |

## Earlier runs are never overwritten

Before a run replaces a file, the old version is saved to
`archive/<date>_<time>_<command>/`, keeping the same folder layout:

- `enrich` **moves** the previous `out/events.json`, `out/run.json`,
  `out/events_ticketmaster.json` and `out/events_kulturradar.json` into
  the archive, so a crashed run can never leave stale output for `eval/` to
  pass on. `dedupe` does the same with `out/events_deduped.json` and
  `out/dedupe.json`, and `match` with `out/events_matched.json` and
  `out/match.json`. `enrich` and `dedupe` also move any old
  `out/events_matched.json` and `out/match.json`, so no match export from
  an older input is left lying next to the new ones (the web page reads
  the database, not these files).
- A live `probe` **copies** the current fixtures into the archive before
  fetching, so a failed fetch still leaves fixtures to run offline on.
- `enrich`, `dedupe`, `match` and every admin change **copy**
  `out/events.db` (SQLite online backup, so the copy is consistent) before
  writing to it: `archive/<date>_<time>_<stage>_db/out/events.db` for the
  CLI stages, `archive/<date>_<time>_admin_override_<n>/...` when an
  override is created and `..._admin_revoke_<n>/...` when one is revoked.
  Every admin click that changes something therefore adds a database copy,
  so the archive grows with clicks (refused changes are copied too). The
  database itself only ever grows.
- The JSON exports are archived only after the database step succeeded,
  right before the new ones are written: if the audit fails (exit 2) or the
  database is busy (exit 3), `out/` is left as it was.

`archive/` and `out/` are git-ignored: they are local history, not part of
the submission.

## Repository layout

```
run.py                  CLI entry point (probe, enrich, dedupe, match, all, serve, mcp, stress, eval)
config/pipeline.yaml    model, temperature, budget, kill-switch thresholds (safety:), match, source settings, audience, languages (informational, not read by code)
config/municipalities.yaml  postcodes and place names -> kommune
config/regions.yaml     regions and their sources (design note, not read by any code)
config/web.yaml         demo page: Entur/Yr on/off, fixed starting points, demo admin login
harness/db.py           SQLite store (out/events.db); the only module with SQL
harness/sources/        one adapter per calendar (hamar_kommune.py, sitemap.py, ticketmaster.py, kulturradar.py), date normalising
harness/stages/         pipeline stages (enrich.py with the injection guard, dedupe.py, match.py), pipeline.py (dedupe+match pass, audit), overrides.py
harness/llm/            Ollama client and mock client
harness/web/            demo web page: stdlib server, admin API, Entur + MET clients (checks, breaker), static UI
harness/mcp_server.py   read-only MCP server (Beveg for AI assistants)
harness/safety.py       kill switch: halt conditions, manual STOP, abandonment
harness/evaluation.py   evaluation harness (run.py eval); judge.py, eval_revert.py
harness/stress.py       prompt-injection stress test; stress_deps.py (+ _baseline) for Entur/MET
harness/places.py       kommune lookup from address, postcode or town
harness/budget.py       turn/token/time budget (unchanged course starter code)
harness/pii.py          redacts emails and phone numbers at extraction
harness/archive.py      keeps earlier outputs instead of overwriting them
harness/models.py       RawItem and Event dataclasses (no person fields)
eval/                   course acceptance checks, one per task (exit 0 = PASS)
checks/                 our checks: SQLite store, evaluation, stress tests, safe operation; run by `all` after eval/
fixtures/               committed source samples (offline input); fixtures/eval/ and fixtures/stress/ are the test sets
tasks/                  task specifications given to the coding agent
docs/                   evaluation, stress tests and safe operation (with evidence in docs/eval/, docs/stress/), prompt log, plan, meeting reports
```

## Context files for the coding agent

The harness was built with a coding agent (Claude Code). These are the files
it works from:

- `CLAUDE.md`: project rules (no personal data, never edit `eval/` or
  `harness/budget.py`, allowed dependencies, run commands)
- `SPEC.md`: problem, users and the checkable definition of success
- `tasks/NNN-*.md`: one specification per task: goal, context, constraints,
  acceptance check, and what is out of scope
- `.claude/settings.json`: agent permissions. For example, the edit tool cannot
  change `eval/` or `harness/budget.py` (a shell command still can, see
  docs/prompt-log.md, 2026-10-27), `.env` cannot be read, and `git push` asks first.
- `.claude/agents/`: the subagents the main session delegates to (`backend`,
  `frontend`, and a read-only `qa` that reviews every change independently)

Tasks 001-003 followed this loop: write the spec and a failing check in
`eval/` first (red), then implement until the check passes (green). Later work
(match, more sources, the exam work) was briefed in the main session, with its
checks in checks/.

## Safe operation

See [`docs/safe-operation.md`](docs/safe-operation.md) for permissions, secrets,
cost and the human-in-the-loop gates. In short, the kill switch works like this:

- **Before publishing:** `run.py enrich` checks each run against four measured
  conditions in `config/pipeline.yaml` `safety:`. These are a source dropping below
  50 % of its last good item count, more than 10 % suspected injections, more than
  25 % failed replies, and a Budget stop with less than 50 % coverage.
- **When a condition trips:** the run is stored, nothing is lost, and the last good
  published set stays live. The command exits 4.
- **Manual switch:** `safety.halt: true`, or a `STOP` file in the project folder
  (gitignored), makes every crawl/model/publish command refuse (exit 5).
  `serve` and `mcp` keep serving.
- **Abandonment:** 3 halted runs in a row, or a real eval with category accuracy
  below 0.80, writes `STOP` automatically. Re-enabling is manual: see "Re-enabling"
  in the doc. Do not re-enable production with a `--mock` run, because it publishes
  mock summaries.
- **Accepted drops:** a probe with a smaller `--max-pages` is not judged (a bigger one is). A real drop
  is accepted with `--accept-drop SOURCE --accept-reason "..."`.

`checks/check_safe_ops.py` tests all of this offline.

## Data and privacy

- Only public event listings are used: hamar.kommune.no/kulturkalender,
  kulturradar.no city pages (never its `/api/`, `/arrangor` or `/admin`) and,
  with a key, the official Ticketmaster Discovery API (never the website).
  The demo page also calls Entur's open APIs (with an `ET-Client-Name`
  header) and MET Norway's Locationforecast (identifying User-Agent,
  responses cached until their `Expires` time, coordinates at 4 decimals).
  The robots.txt and terms rules per source are in
  [Ticketmaster source](#ticketmaster-source),
  [Kulturradar source](#kulturradar-source) and
  [Live probe](#live-probe-refreshes-the-fixtures).
- The data model has no fields for performers, contacts or organiser persons.
- Emails and phone numbers are redacted when pages are parsed
  (`harness/pii.py`) and checked again, independently, in `eval/`. Names of
  performers can appear in titles and descriptions as the public listing
  wrote them; they are never stored as a field.
- Source text is treated as data, not instructions: suspected prompt
  injections are held back and never published, whatever `show_unenriched`
  says; only the admin page lists them (`docs/stress-injection.md`).
- A Google Maps API key embedded in the source HTML is replaced with
  `key=REDACTED` before raw pages are saved.
- Secrets live in environment variables or a local `.env` (git-ignored);
  `.env.example` lists the names only.
