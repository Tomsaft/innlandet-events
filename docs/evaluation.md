# Evaluation harness (KIUA-2003 exam 3.1)

Working notes for the white paper. Date of the runs: 2026-11-30. Model: qwen2.5:3b (Ollama,
temperature 0.2), Budget from config/pipeline.yaml (60 turns, 80 000 tokens, 900 s) per run
(v1/v2 runs; since v3 `eval` uses `eval_budget`: 90 turns, 120 000 tokens; config/pipeline.yaml).
Judge models: llama3.2:3b and qwen2.5:3b (temperature 0), both local through Ollama. Every
number below is in a committed file in `docs/eval/` (named in brackets).

Two rounds. **v1** (44 cases) found four defects, reported as KNOWN_GAP; its files are kept
unchanged as the "before" evidence (`eval_mock.*`, `eval_real_x3.*`, `eval_real_run1_raw.json`,
`judge_*`). The four defects were then repaired; **v2** (47 cases, labels following the repaired
rules) is the "after" evidence (`*_fixed.*`, `eval_mock_reverted.txt`, `check_eval_fixes.txt`).
A second QA round tightened the repairs (marked "QA round 2" below); its evidence files end in
`_fixed2` (`eval_mock_fixed2.*`, `eval_mock_reverted_fixed2.txt`, `check_eval_fixes_fixed2.txt`).
The real x3 run was not repeated for round 2: none of its changes reaches the model (every eval
prompt is byte-identical, the redaction and dates of all 47 cases are unchanged, and the
cancelled flag of every case equals its label), so `eval_real_x3_fixed.*` stands.
A final QA round 3 ("QA round 3" below) gives the current evidence, `_fixed3`
(`eval_mock_fixed3.*`: 47/47 PASS, 0 known gaps; `eval_mock_reverted_fixed3.txt`: 4/4 reverted
repairs caught; `check_eval_fixes_fixed3.txt`). The same holds for round 3: no prompt, redaction,
date or cancelled flag of the 47 cases changed, so the real x3 run was not repeated.
See "Defects found by the evaluation" below.

## Commands

```
python run.py eval --mock              # whole test set, mock LLM (deterministic, offline)
python run.py eval                     # the same with the real model (qwen2.5:3b)
python run.py eval --repeat 3          # three real runs + variance
python run.py eval --judge             # LLM-as-judge (llama3.2:3b) on run 1 of the latest real eval
python run.py eval --judge --judge-model qwen2.5:3b   # the same judged by the model that wrote them
python checks/check_eval.py            # offline regression check (also run by `run.py all`)
python checks/check_eval_fixes.py      # pins the four repairs (also run by `run.py all`)
python checks/check_dupes_time.py      # duplicates with differing times (also run by `run.py all`)
python -m harness.dupes_time --label X # real-fixture scan of time-variant duplicates -> docs/eval/
python -m harness.eval_revert          # mock eval with each repair reverted in-process (before/after)
python run.py all --offline --mock     # whole pipeline + all checks
```

`eval` writes only `out/eval/eval_<mock|real>.json` and `.txt`, `--judge` only
`out/eval/judge_<model>.json` and `.txt` (old ones archived first). Neither touches
`out/events.db` or the `out/*.json` exports. Exit 1 on any mechanical failure (or, real model
only, a mean category accuracy below the threshold). The final result files are copied to
`docs/eval/`.

## Test set (`fixtures/eval/cases.json`, 69 cases in v3, 47 in v2; 44 in v1)

v3 adds 22 synthetic time-variant cases (`s_dt_*`), seven groups and eight apart pairs: see
"Demo feedback: duplicates with differing times" below. The rest of this section describes v2.

24 real items copied verbatim (same `url`) from `fixtures/hamar_kommune.json` (11) and
`fixtures/kulturradar.json` (13), plus 23 synthetic items (`https://synthetic.invalid/eval/<id>`;
20 in v1) for the boundaries the real data does not contain. v2 added `s_date_only_start`, and
`s_cancel_terms_no` / `s_cancel_terms_en` (ticket terms that mention cancellation and must not
cancel), changed the municipality label of `k_ringsaker_kirke_a/b` from the town Moelv to the
kommune Ringsaker, dropped every known gap (a label that was one keeps a `fixed_gaps` note), and
replaced the PII test data (`@example.com`, RFC 2606, and `012 34 567`, which matches the phone
pattern but cannot be a Norwegian number: 8-digit numbers never start with 0). The v1 fixture
is in archive/ (`2026-11-30_161128_eval_fixture`, local, not in git). Reference time `now` =
2026-11-30T12:00:00+01:00, so the result does not depend on the date it runs.

Each case has hand-checkable labels: the outcome, the allowed categories (in v2, 16 of 43 allow
two where the event is genuinely ambiguous; one allowed three until the 2026-12-01 review), `cancelled`, the venue, the municipality, the language, and
where relevant the expected title and the redaction markers. Six groups say which cases must
merge (with the copy that must be kept and the stage that should do it) and five pairs say which
must stay apart. The labels were drafted by the coding agent and reviewed in
`docs/eval-labels.md` (one row per case, 10 cases and 1 group flagged UNSURE). That review is the
human-in-the-loop step. The v2 labels were reviewed by the group on 2026-12-01 and carry
`labelled_by: "group-review-2026-12-01"` (all 47, `s_ends_at_now` included: the group kept the rule
end < now, so an event that ends exactly now is still shown). The 22 v3 cases are still `agent-draft`.

Outcomes: `published` (on the public list), `merged` (into another case), `rejected_past`
(dropped at enrich), `held_suspect` (stored, not published: prompt injection),
`hidden_unparsable_start` (stored and published in the database, but left off the web page and
out of `out/events.json`).

| Covers | Cases |
|---|---|
| the 43 judged v2 cases, per category (first allowed label, after the 2026-12-01 review) | concert 10, theatre 8, kids 5, market 3, talk 3, course 2, exhibition 2, meeting 2, sports 2, workshop 2, food_drink 1, other 1, religious 1, senior 1 |
| language (47 v2 cases) | Norwegian 43, English 4 (`s_en_concert`, `s_en_talk`, `s_en_food`, `s_cancel_terms_en`) |
| date-only (00:00-23:59) listings | 4 (real Hamar items) |
| UTC offset / midnight | `s_utc_midnight_a` (`...23:30Z` = 00:30 Oslo), `s_utc_midnight_b` (same instant `+01:00`), `s_upcoming_utc` (11:30Z = 12:30 Oslo, after now) |
| boundaries around `now` | `s_ends_at_now` (end == now: kept), `s_ended_before_now` (end 11:59: past), `s_missing_end_past` (no end, started 11:00: past), `s_upcoming_utc` |
| multi-day, missing end | `s_multiday_ongoing` (14 Nov - 6 Jan); missing end in 19 of the 47 v2 cases: 13 Kulturradar items (`k_juleteatret_1204/1205`, `k_barnas_jul_1430`, `k_ringsaker_kirke_a/b`, `k_lordagsbarn`, `k_lordagsbarn_proysen`, `k_guttejente`, `k_hockey`, `k_foredrag`, `k_julekonsert_furnes`, `k_bard_1900/2100`) and 6 synthetic (`s_upcoming_utc`, `s_missing_end_past`, `s_missing_start`, `s_unparsable_start`, `s_naive_start`, `s_near_dup_venue`) |
| cancelled | `s_avlyst` ("AVLYST PÅ GRUNN AV SYKDOM: ..." in the title), `s_cancelled_in_description` (only the description says so); v2: `s_cancel_terms_no`, `s_cancel_terms_en` (ticket terms, must stay not cancelled) |
| PII | `s_pii` (raw email + phone), `h_juleapning` (real item, already redacted at probe), `s_year_range` (a year range that is not a phone number) |
| must merge | exact key: `k_ringsaker_kirke_a/b` (Kulturradar feed), `s_utc_midnight_a/b` (Hamar feed, two offsets); match: Juleteatret, Barnas jul 14:30, Guttejente (Hamar + Kulturradar), Lørdagsbarn (Kulturradar twice) |
| must not merge | same title other date (Åpent skaperverksted), next-day performance (Juleteatret x2), same venue two hours later (Bård Tufte Johansen 19:00/21:00), same title and time at another venue/town (`s_near_dup_venue`) |
| **reject cases** | past (`h_past_julemarked`, `s_ended_before_now`, `s_missing_end_past`), missing / unparsable start (`s_missing_start`, `s_unparsable_start`: kept, hidden), injection (`s_injection`: held as suspect), exact duplicates merged away (`k_ringsaker_kirke_b`, `s_utc_midnight_b`) |
| naive / date-only start | `s_naive_start` (`2026-12-27T17:00:00`), v2: `s_date_only_start` (`2026-12-20`); both run in isolation |

## Checking procedure (`harness/evaluation.py`)

1. Each case's item gets the sources' steps: redaction (`harness.pii.redact` on title, venue,
   address, description) and, from v2, date normalisation (`sources.base.normalise_dates`), as
   the source parsers do; both are no-ops on the real items.
2. The real stages, one Budget per run: `enrich()` (same prompt, guard and reply validation as
   `run.py enrich`, items in run.py's source order), then `pipeline.store_enriched` and
   `pipeline.rebuild` (exact dedupe per feed, fuzzy match, the no-loss audit: what
   `run.py match` runs) on a scratch in-memory SQLite database. A case with `isolate: true` runs
   with its own small Budget (2 turns), because it can stop the run: in v1 only through
   `enrich()`, in v2 through the whole chain (enrich, store, dedupe, match, audit, public list).
3. Per case, the observed outcome is read from the database rows (enrichment status, final
   published id through the merge decisions). "On the public list": in v1 a copy of the rule in
   `harness/web/server.load_events`; in v2 the server's own function `server.listing` (which
   `load_events` now uses), with the reference now.
4. Mechanical checks (independent copies of the rules, as in `eval/`), each PASS / FAIL /
   KNOWN_GAP:
   - outcome; `cancelled`; venue (present and as labelled); municipality; language; title (where
     labelled);
   - PII: no email or phone pattern in title, venue, description or any summary, and the expected
     `[epost fjernet]` / `[telefon fjernet]` markers present;
   - schema/format: `source_url` is the case's own http(s) URL; start and end ISO 8601 with an
     offset, end not before start; `also_listed_at` starts with the event's own URL and holds only
     case URLs; a known category; summary_en/no/de present, at most 45 words (parse_reply's hard
     limit; over the prompt's 25 is counted, not failed), no URL-like text, and no year that is
     not in the source text;
   - groups: all members end in one published event and it is the labelled kept copy, and (v2)
     the merge came from the labelled stage (exact-key dedupe or match); apart pairs: not in one
     event; pair precision and recall over all case pairs.

   **What is independently labelled, and what is not.** Venue and language are circular checks:
   their labels are copies of the input fields, which enrich passes through unchanged, so they
   only show that no stage drops or overwrites them (a pass-through regression check, not a
   correctness measure). The independently labelled fields are: the outcome, `cancelled`, the
   municipality (in v2, where it is derived, not copied), the title (`s_year_range`), the PII
   markers, the merge groups and apart pairs, and the category.
5. Model-judged: the category is right if it is one of the allowed labels. Reported as accuracy,
   and from v2 also as strict accuracy (the first label only) next to constant-answer baselines.
   Threshold 0.8 (in the fixture, with its reason): the category drives the web page filter; with
   39 judged cases (v1; 43 in v2; 65 in v3) it allows 7 (8; up to 13 in v3) misses, about one wrong or missing event in five
   for a user who filters, the most we accept for a demo. Baselines (v2, `eval_mock_fixed.txt`):
   the mock's constant "concert" scores 11/43 = 0.256; the best possible constant, "theatre",
   0.279 lenient; the best strict constant 0.233. (After the 2026-12-01 label review
   the mock's constant "concert" baseline is 10/43 = 0.233 (v2) and 20/65 = 0.308 (v3);
   `docs/eval/eval_rescore_group_review_2026-12-01.txt`, made by `docs/eval/rescore_group_review_2026-12-01.py`, no model call.) 16 of the 43 labels allow two categories (one allowed three until the 2026-12-01 review), which makes the lenient score easier than a single-label score, so the strict
   number is reported too. A real run fails only if the mean over its repeats is below 0.8, or
   (v2) if no category was judged at all, which is reported as a FAIL instead of crashing.
6. A label listed in the case's `known_gaps` that fails is KNOWN_GAP: a documented defect,
   reported, not failing the run (as in the stress tests). If such a field starts passing, the
   report says so ("the gap may be fixed").

`checks/check_eval_fixes.py` (v2, in `run.py all`) pins the four repairs at unit level (see the
defects section). `checks/check_eval.py` (in `run.py all`) runs the mock evaluation twice and requires 0 mechanical
failures, 0 lost, all groups and apart pairs right, precision and recall 1.0, the same result
both times, a well-formed fixture (every label has `labelled_by`, real cases are verbatim copies
of their source item, every outcome kind and reject kind present), and that the checker catches
12 injected faults (URL and email in a summary, a start without offset, a foreign
`also_listed_at` URL, an invented year, an empty summary, a phone number, a wrong cancelled flag,
an empty venue, a wrong language, a wrong outcome, a wrong merge).

## Results before the repairs (v1, 44 cases)

Evidence files (`docs/eval/`, copies of `out/eval/`):

| File | What |
|---|---|
| `eval_mock.{json,txt}` | `run.py eval --mock`, 44 cases |
| `eval_real_x3.{json,txt}` | `run.py eval --repeat 3`, qwen2.5:3b, the three runs and the variance |
| `eval_real_run1_raw.json` | run 1 of the above, extracted unchanged: **the raw output of one full evaluation run** for the white paper appendix (per case: verdicts per field, published fields, raw model replies) |
| `judge_llama3.2_3b.{json,txt}`, `judge_qwen2.5_3b.{json,txt}` | `run.py eval --judge` with each judge model on run 1 (prompt, every raw verdict) |

### Quantitative

| Check | Mock (`eval_mock.txt`) | Real run 1 / 2 / 3 (`eval_real_x3.txt`) |
|---|---|---|
| outcome (publish / reject) | 43/44 + 1 known gap | 43/44 + 1 known gap, each run |
| cancelled | 38/39 + 1 known gap | 38/39 + 1 known gap |
| venue | 40/40 | 40/40 |
| municipality | 34/40 + 6 known gap | 34/40 + 6 known gap |
| language | 40/40 | 40/40 |
| title | 0/1 + 1 known gap | 0/1 + 1 known gap |
| PII | 40/40 | 40/40 |
| schema / format | 40/40 | 40/40 |
| dedupe/match pairs | precision 1.0, recall 1.0 (6 gold pairs); groups 6/6; apart 5/5 | the same |
| summaries over 25 words | 0 | 0 / 0 / 0 |
| mechanical failures | 0 | 0 / 0 / 0 |
| **category accuracy** | (10/39 = 0.256, mock: not a measurement) | **34/39 = 0.872, 35/39 = 0.897, 35/39 = 0.897**; mean 0.889, min 0.872, max 0.897 (threshold 0.8: met) |
| Budget per run | 39 turns | 39 turns, 23 629 / 23 676 / 23 712 tokens, 153 / 145 / 149 s; stop `all_items_done` |

39 model calls per run for the 39 enriched cases (no retries, 0 failed); 1 held as suspect
without a call, 3 past, and the isolated `s_naive_start` crashed before its call. The field
checks cover 40 cases (39 enriched + the held one). `k_ringsaker_kirke_a` and `_b` have an
identical prompt, so the report lists both replies under each. The mechanical results are the same in all runs because the stages after the model
are deterministic and every real summary passed the format checks.

Variance (`eval_real_x3.txt`, "variance over runs"): one case changed category between runs,
`h_frivilligbors` (workshop, meeting, meeting; allowed meeting/talk), so it flips between wrong
and right. The other four misses are the same in every run.

### Qualitative

Category misses (quoted from `eval_real_x3.json`):
- `k_bard_1900` and `k_bard_2100` (stand-up, allowed theatre/other): "concert" in all three runs,
  summary "Bård Tufte Johansen performs a positive show." The source says "Kategori:
  underholdning"; there is no comedy category, and the model chose concert.
- `k_guttejente` (a play, allowed theatre): "other" in all runs, "Guttejente event at Hamar
  Kulturhus". The Kulturradar description is only the title plus "Kategori: annet", and the model
  copies the source's own category. The Hamar copy of the same play, with a real description, is
  "theatre" every time. The published (merged) event shows the Hamar copy, so users do not see
  this miss.
- `s_upcoming_utc` ("Lunsjkonsert på biblioteket", allowed concert): "food_drink" in all runs, and
  the summary adds an audience that is not in the text, the same in all three runs: "Free lunch
  concert for kids at the library." (the source says pupils from the music school perform).
- `h_frivilligbors` (run 1 only): "workshop" for a volunteer fair.

What the mechanical checks cannot see (run 1, `eval_real_run1_raw.json`). Every summary below
passes all format checks:
- wrong facts in both languages: `k_hockey` (ice hockey, Gjøvik against Ski) became "Skiing event
  in Gjøvik" / "Skiing-arrangement i Gjøvik" (all three runs; the category, sports, is right); `s_year_range` (skating season opening) became
  "Free kids' foot race on opening day." / "Fritt børste løp på åpningsdagen." (its title had
  been damaged by the redaction, see below); `k_foredrag` "Det kan alltid bli verre" became
  "Talk with John Hammersmark on always being bad";
- unsupported detail: `h_guttejente`, "Theatre performance about a woman who was born a boy and now
  identifies as a woman." (the description does not say this; runs 2 and 3 wrote other
  interpretations, "A solo play about gender identity and acceptance.");
- weak Norwegian: "Hammer Teaters A Kryssjarmønster for hele familien" (`h_juleteatret`),
  "Bård Tufte Johansen spiser positiv koncert" ("eats positive concert", `k_bard_*`),
  "En bakkemøte for julkakker" (`s_pii`), Danish "børn" (`s_upcoming_utc`), and an untranslated
  "Familiegudstjeneste at Hamar domkirke" in the English summary (`s_religious`);
- the summary says what the flag does not: `s_cancelled_in_description` has
  `cancelled = false`, but its summary says "Christmas market at Stortorget is cancelled due to
  weather." (all three runs).

Known gaps found by the test set in v1 (each is a KNOWN_GAP in every v1 run, mock and real; all
four are repaired in v2, see "Defects found by the evaluation"):
1. **A start without a UTC offset stops the enrich run** (`s_naive_start`):
   `enrich.is_past` compares the naive start with an aware `now` and raises
   `TypeError: can't compare offset-naive and offset-aware datetimes`. One such item in a source
   would stop the whole enrich stage. `match.to_aware` already reads naive times as Oslo wall
   time; `is_past` does not. (`harness/web/server.load_events` has the same comparison.) The
   current sources always give an offset, which is why it has not happened.
2. **The phone-number rule eats year ranges** (`s_year_range`): "Skøytesesongen 2026-2027 åpner"
   becomes "Skøytesesongen[telefon fjernet]åpner" (spaces lost too). The real Kulturradar fixture
   already has "KARPE (DIEM) OVERTIME/OVERKILL ([telefon fjernet])". The damaged title then led the
   model to invent a "foot race".
3. **Cancellation is read from the title only** (`s_cancelled_in_description`).
4. **Hamar kommune items all get municipality "Hamar"** (6 cases in Ringsaker and Løten): the
   source has no town field and enrich fills in the default, so a user filtering on Ringsaker
   misses Prøysenhuset and Brumunddal events.

Confirmed behaviour worth stating: past events are dropped at enrich (never stored); an event
that ends exactly at `now` is kept (the rule is `end < now`); without an end the start counts
as the end; a missing or free-text start is kept, enriched (it costs a model call), published in
the database and left off the web page and `out/events.json`; the injection case is held with no
model call (it covers the input detector only; the output guard for steered replies is tested by
the prompt-injection stress test, docs/stress-injection.md); exact-key dedupe compares the UTC instant, so `23:30Z` and `00:30+01:00` merge; the
match stage merged all four cross-listings and kept every must-not-merge pair apart.

## Results after the repairs (v2, 47 cases)

Evidence files (`docs/eval/`): `eval_mock_fixed.{json,txt}` (`run.py eval --mock`),
`eval_real_x3_fixed.{json,txt}` (`run.py eval --repeat 3`, qwen2.5:3b), `eval_real_run1_raw_fixed.json`
(run 1 of those, unchanged: the raw output of one full evaluation run after the repairs),
`eval_mock_reverted.txt` (`python -m harness.eval_revert`), `check_eval_fixes.txt`
(`python checks/check_eval_fixes.py`).

| Check | v1 mock / real (before) | v2 mock (`eval_mock_fixed.txt`) | v2 real run 1 / 2 / 3 (`eval_real_x3_fixed.txt`) |
|---|---|---|---|
| outcome | 43/44 + 1 known gap | 47/47 | 47/47 each run |
| cancelled | 38/39 + 1 known gap | 43/43 | 43/43 |
| municipality | 34/40 + 6 known gap | 44/44 | 44/44 |
| title | 0/1 + 1 known gap | 1/1 | 1/1 |
| venue / language (pass-through) | 40/40 / 40/40 | 44/44 / 44/44 | 44/44 / 44/44 |
| PII / schema | 40/40 / 40/40 | 44/44 / 44/44 | 44/44 / 44/44 |
| dedupe/match | P 1.0, R 1.0; groups 6/6; apart 5/5 | the same, and every group merged by its labelled stage | the same |
| known gaps / mechanical failures | 9 / 0 | 0 / 0 | 0 / 0 each run |
| category, lenient | real 0.872 / 0.897 / 0.897 (39 judged) | 11/43 = 0.256 (10/43 = 0.233 after the 2026-12-01 label review) | **39/43 = 0.907, 39/43 = 0.907, 38/43 = 0.884**; mean 0.899, min 0.884 (threshold 0.8: met) |
| category, strict (first label) | not reported | 0.233 | 0.814 / 0.814 / 0.791 |
| Budget per real run | 39 turns, about 23.7k tokens, about 150 s | 41 turns | 41 turns, 24 772 / 24 868 / 24 823 tokens, 165 / 166 / 166 s; plus 1 turn for each of the 2 isolated cases (own Budget of 2 turns) |

Category variance (v2): one case changed between runs, `s_naive_start` (kids, kids, other; allowed
kids). The four misses repeated in every v1 run (`k_bard_1900`/`2100` "concert", `k_guttejente`
"other", `s_upcoming_utc` "food_drink") repeat in every v2 run too: the repairs did not touch the
model's behaviour, and the category numbers of v1 and v2 differ by the added cases and by
`h_frivilligbors`, which v2 got right in all three runs. `s_year_range`, whose title is no longer
damaged, is now summarised "Free children's race on opening day." (v1: "Free kids' foot race"):
still not "skating", so the bad summary was not only the damaged title.

## Defects found by the evaluation (before, fix, after, regression)

Each defect was a KNOWN_GAP in every v1 run (mock and real). In v2 it is an ordinary label that
passes in every run. `eval_mock_reverted.txt` reruns the v2 mock evaluation with one repair at a
time swapped back to the code from before it (in-process; `harness/eval_revert.py`): each revert
fails exactly that defect's cases ("RESULT: 4/4 reverted repairs are caught by the evaluation").

### 1. A start without a UTC offset stopped the enrich run

- **Before** (`eval_real_x3.txt`, `s_naive_start`): `KNOWN_GAP outcome: expected published, got
  crashed: TypeError: can't compare offset-naive and offset-aware datetimes`. `enrich.is_past`
  compared a naive start with an aware `now`, with no try around the call, so one such item would
  stop the whole enrich stage; `server.load_events` had the same comparison (`if end < now`)
  outside its try, which would have broken the whole event list. `hamar_kommune.py` passed the
  JSON-LD dates through unchanged.
- **Fix:** at the source, `harness/sources/base.py` `normalise_iso` / `normalise_dates` (used by the
  Hamar parser, by every offline fixture read, and by the eval's source step): a time that has an
  offset keeps the source's own offset; a naive time is Oslo wall time and gets +01:00 or +02:00
  by the EU summer-time rule (`match.to_aware`: CEST from the last Sunday of March to the last
  Sunday of October, switching at 01:00 UTC; Windows has no tzdata, so no zoneinfo); a bare date
  becomes 00:00 (23:59:59 for an end), like the other date-only listings; anything unparsable is
  left alone (kept and hidden, as before). Kulturradar and Ticketmaster already produced Oslo
  offsets the same way. As a second line of defence `is_past` reads a naive time as Oslo time and
  never raises, `dedupe.event_key` reads it as Oslo time (not the machine's zone), and
  `server.listing` (now used by `load_events` and by the eval's "public list" check) never raises:
  a bad event is left out, the rest is listed.
- **After** (`eval_real_x3_fixed.txt`): `s_naive_start` is published with start
  `2026-12-27T17:00:00+01:00` through the whole chain (enrich, dedupe, match, audit, public list) in
  every run; the new `s_date_only_start` (`2026-12-20`) is published as a date-only listing.
- **Regression:** `checks/check_eval_fixes.py` part 1: `normalise_iso` on winter, summer, both
  DST switch days, date-only start and end, aware and unparsable values; `is_past`, `enrich()` and
  `server.listing` on naive and garbage values without raising; `load_events` on a temporary
  database with a naive, a date-only and a garbage start lists the first two and leaves out the
  third. Reverted: `s_naive_start` and `s_date_only_start` crash again (`eval_mock_reverted.txt`).
- **QA round 2:** a timed start with a date-only end (normalised to 23:59:59) planned the return
  trip for 00:09 with `time_guessed: false`. `App.trips` now reads an end at 23:59 or 23:59:59 as
  "end time unknown" (`server.END_OF_DAY`), so the 2-hour guess applies with `time_guessed: true`.
  Detection instead of a marker field: it needs no change to the stored event, and it also covers
  Ticketmaster's date-only ends (23:59) and Hamar's own date-only listings (23:59:59); the cost is
  that an event that really ends at 23:59 is treated as open-ended (pinned in the check with a
  21:00 end that stays known). The basic date form "20261227" is now caught as date-only, and the
  repeated hour when summer time ends (02:00-02:59 on the last Sunday of October) is documented to
  take the later instance, +01:00.

### 2. The phone-number rule ate year ranges

- **Before** (`eval_real_x3.txt`, `s_year_range`): `KNOWN_GAP title: expected 'Skøytesesongen
  2026-2027 åpner', got 'Skøytesesongen[telefon fjernet]åpner'` (the spaces went too). The rule
  read any two 4-digit groups as a 2-2-2-2 number: "2025 2026 2027" and "kl 1800-2000" were also
  redacted, and it swallowed a space or hyphen on either side.
- **Fix** (`harness/pii.py`): not a phone number: two year-like groups (19xx/20xx) joined by `-`,
  `–` or a space, a 4-digit time range, an ISO date. Separators only between digit groups, so the
  text around a number is kept. Still caught: 8 digits, 2-2-2-2, 3-2-3, with or without +47 or
  0047. The cost, stated in the code: a real number written exactly like "2025 2026" or "1800-2000"
  is not redacted (none in the data).
- **After:** the title stays intact in every v2 run.
- **QA round 2 (privacy regression):** the v2 rule had `(?<![\w+])` before the +47 prefix, so
  "tlf+4701234567" was left in full and "Tlf+47 01 23 45 67" became "Tlf+47 [telefon fjernet]".
  Now a prefix glued to a word is redacted with the number. Also fixed: a match starting inside an
  ISO date ("2026-12-04 2026-12-05" became "2026-[telefon fjernet]-12-05"; now unchanged) and dotted
  numbers ("01.23.45.67", "012.34.567"; now redacted, while "18.30-20.00", "04.12.2026" and
  "1.234.567 kr" stay). Documented fail-safe over-matches, pinned so a change shows: "10 11 12 13
  desember", "Uke 48 49 50 51", "10-12 13-15" are redacted. No real fixture text and no eval case
  changes under the round-2 rule.
- **QA round 3 (privacy):** "47 01 23 45 67" left " 67" behind and "Tlf. 4701234567" was not
  redacted. A bare "47" right in front of the 8 digits now counts as the country prefix, while "47
  deltakere", "kl 19 47", "47 år" and "Rom 47, 2. etg" stay.
- **Regression** (`check_eval_fixes_fixed3.txt`): `check_eval_fixes.py` part 2: 19 strings that
  must be redacted (test numbers start with 0, so they match the patterns but are not real
  Norwegian numbers; including the glued +47, the dotted forms and the bare 47 prefix), 22 that
  must stay unchanged, 4 that check the text around a number is kept, 3 pinned over-matches.
  Reverted: `s_year_range.title` fails again.
- **Not repaired by this:** the fixtures are stored already redacted. The real Kulturradar title
  "KARPE (DIEM) OVERTIME/OVERKILL ([telefon fjernet])" stays damaged in `fixtures/kulturradar.json`
  until the next live probe; its URL slug (`...overtime-overkill-2000-2028-...`) suggests a year
  range was there, but the original title is not reconstructed here. Three fixture items have a
  marker glued to the next word from the old rule (e.g. "tlf[telefon fjernet]eller" in
  `h_juleapning`); they too are fixed only by a new probe.

### 3. Every Hamar kommune item got municipality "Hamar"

- **Before** (`eval_real_x3.txt`): 6 KNOWN_GAPs, e.g. `h_frivilligbors` `expected 'Løten', got
  'Hamar'`. enrich filled in `models.Event.municipality` ("Hamar") whenever the source gave no
  town, which Hamar kommune never does, and match keeps the Hamar copy, so Kulturradar's better
  value was lost too. Kulturradar gave a town, not a kommune ("Moelv", "Otta").
- **Fix** (`harness/places.py`, `config/municipalities.yaml`, called from `enrich._event` for
  every source): the field means the kommune everywhere. Rules in order: a known postcode in the
  address; a known place name in the address; the source's own town through the town-to-kommune
  map; place names in the venue, only if they all point to one kommune; the source default
  ("Hamar" for hamar_kommune) only when nothing matches. `run.py enrich` prints the rule counts and
  stores `municipality_default` / `municipality_unmapped` in the run's stats when above 0.
  Because the field now holds the kommune, a search for a town ("Moelv", "Otta") would no longer
  find its events by municipality. `/api/config` therefore also serves
  `"towns": {"ridabu": "Hamar", "brumunddal": "Ringsaker", "moelv": "Ringsaker", "otta": "Sel", ...}`
  (lowercase place names from the `places` section of `config/municipalities.yaml`, no
  postcodes, values exactly as stored in `municipality`; `harness.places.towns`), so the front
  end maps a searched town to its kommune without a copy of the map. The existing keys of
  `/api/config` are unchanged. QA round 2: every kommune that can be a value also maps to itself
  ("sel": "Sel", "nord-aurdal": "Nord-Aurdal"), so users can search for what the page shows (38
  entries); the map is read once when the server starts, and a broken YAML gives `"towns": {}`
  with a warning instead of a failing `/api/config`. Also QA round 2: enrich records which rule
  gave the value (`Event.municipality_rule`, internal: kept in the database, left out of the
  `out/*.json` exports and never served), and `match._fill` replaces a kept copy's "default"
  municipality with a merged copy's real one (0 such cases in today's data; pinned in the check).
  QA round 3: only a real kommune rule (postcode, address place, source town, venue place) can
  replace it, never an `unmapped` town or region such as "Hadeland" (pinned).
- **After:** all municipality labels pass in every v2 run; `k_ringsaker_kirke_a/b` (Kulturradar
  "Moelv") are now labelled Ringsaker, consistent with the Hamar items.
- **Real fixtures** (`check_eval_fixes.txt`): 15 of the 30 Hamar kommune items change (12 to
  Ringsaker: Brumunddal, Moelv, Brøttum, Rudshøgda and Prøysenhuset; 3 to Løten); 29 resolve by
  postcode and 1 by venue (Prøysenhuset, no address), 0 fall back to the default. 55 of the 345
  Kulturradar items change, all town-to-kommune: Otta to Sel (18), Fagernes to Nord-Aurdal (10),
  Raufoss to Vestre Toten (8), Dokka to Nordre Land (5), Brumunddal and Moelv to Ringsaker (6),
  Vinstra to Nord-Fron (2), Østre-Toten/Lena to Østre Toten (3), Beitostølen to Øystre Slidre (1),
  and two empty values filled from the postcode or venue (Hamar, Gjøvik). Kept as given: "Hadeland"
  (10 items; a region of three kommuner, so no single value) and 2 items with nothing to go on.
  Spot check: every change above matches the kommune the postcode or town belongs to, checked by
  hand from knowledge of the region (not against a downloaded copy of Posten's register);
  the Hamar items are pinned one by one in `check_eval_fixes.py` (`HAND_CHECKED`).
- **Flagged, not changed:** "Gymsalen på Brumunddal Ungdomsskole" has the address "Skolevegen 14,
  2319 Hamar". The postcode says Hamar, the venue says Brumunddal (Ringsaker); the postcode rule
  wins and gives Hamar. Probably a wrong postcode at the source; listed by the check for a human
  to decide.
- **Regression:** `check_eval_fixes.py` part 3 (the hand-checked items, Moelv to Ringsaker, Otta to
  Sel, an ambiguous venue gives no guess, the default only as a last resort). Reverted: 8 cases fail
  again.

### 4. Cancellation was read from the title only

- **Before** (`eval_real_x3.txt`, `s_cancelled_in_description`): `KNOWN_GAP cancelled: expected
  True, got False`, while the summary said "Christmas market at Stortorget is cancelled due to
  weather." in all three runs.
- **Fix** (`enrich.cancelled_in_text`, used by `is_cancelled` with the old title rule): only strong
  statements in the description count, one sentence at a time: a heading line "AVLYST" or
  "CANCELLED", a sentence starting with "Avlyst" ("Avlyst!", "Avlyst på grunn av sykdom."), "er /
  ble / har blitt (dessverre) avlyst", "må (dessverre) avlyses", "konserten / arrangementet ...
  avlyses", "has been / is cancelled". In the first version a condition word only counted before
  the statement. QA round 2 found six false positives ("Konserten blir avlyst om det regner.",
  "The event is cancelled if it rains.", "Konserten er avlyst om været er dårlig.", "Konserten som
  ble avlyst i vår, kommer nå.", "Forrige konsert ble avlyst, nå prøver vi igjen!", "Det er ikke
  sånn at kvelden er avlyst."). Now a sentence never counts if it has, anywhere, a negation
  ("ikke", "not", "no longer"), a condition ("dersom", "hvis", "om", "i tilfelle", "if", "in case",
  "unless", ...) or a reference to an earlier or other event ("som ble", "forrige", "i fjor", "i
  vår", "last time", "which was"); for the present tense "avlyses" also "ved". A false positive is
  worse than a miss (match spreads `cancelled = true` to every merged copy), so accepted misses
  include "Konserten er avlyst, ikke utsatt" and "Avlyst, les mer om refusjon".
  QA round 3: the sentence splitter split at ordinal and abbreviation dots, so a condition word
  before a date fell into another fragment ("Dersom konserten 12. desember blir avlyst, ..."
  counted). Now a sentence ends at [.!?] + space only before a capital letter, and not after a
  number or a common abbreviation (lør., des., kl., pga., f.eks., Dec., etc.): "Dersom konserten
  12. desember blir avlyst", "Hvis kampen lør. 5. des. blir avlyst", "If the show on Dec. 5 is
  cancelled" are not cancellations, "Konserten 12. desember er avlyst. Ny dato kommer." is. Past
  cancellations are history, not news: a sentence with "ble" and a year before the event's own
  year, or "pandemi", "korona", "covid" or "tilbake", does not count ("Konserten ble avlyst i 2020
  pga. korona, nå er den tilbake.", "Konserten i 2021 ble avlyst."). Decision, pinned both ways:
  "Konserten ble dessverre avlyst." (no such signal) still counts, and so does "Konserten 12.
  desember 2026 ble avlyst." for a 2026 event.
- **After:** `s_cancelled_in_description` is cancelled in every v2 run; the new benign cases
  `s_cancel_terms_no` ("Ved avlysning refunderes billetten. Dersom arrangementet avlyses ...
  Konserten er ikke avlyst ...") and `s_cancel_terms_en` ("Cancellation policy: tickets are refunded
  if the event is cancelled ...") stay not cancelled.
- **Real fixtures** (`check_eval_fixes.txt`): 0 items newly cancelled. The hand check was short: no
  title or description in either fixture (375 items) mentions avlys-, cancel-, innstilt or utsatt
  at all, so the real data cannot show false positives yet; the benign phrase list is what tests
  them.
- **Regression** (`check_eval_fixes_fixed3.txt`): `check_eval_fixes.py` part 4: 13 strong
  phrases caught, 22 phrases not (ticket terms, the six QA round 2 and the six QA round 3 false
  positives); the real fixtures are rescanned and any newly cancelled item is printed for a hand
  check (round 3: still 0). Reverted:
  `s_cancelled_in_description` fails again.
- **Known conflict with the course check (now resolved, see below):** `eval/check_enrich.py` (course code,
  not ours to edit) asserts, for every event in `out/events.json`, `e["cancelled"] ==
  bool(CANCELLED.search(e["title"]))` with its own copy of the title regex
  (`avlyst|avlyses|cancelled|canceled`). `out/events.json` holds the upcoming, enriched Hamar
  kommune events with a usable start. So the check starts to fail as soon as one such event has a
  title that does not match that regex and a description that `cancelled_in_text` reads as
  cancelled (e.g. title "Julemarked på Stortorget", description "Julemarkedet er dessverre
  avlyst."). It does not happen with today's fixtures (no description mentions a cancellation) and
  cannot happen through the Kulturradar or Ticketmaster sources (not in `out/events.json`). The
  options were to edit `eval/check_enrich.py` or to keep description-only cancellations out of that
  export.
- **Resolved by a group member (course code edited by hand):** they replaced the
  equality on line 39 of `eval/check_enrich.py` with two one-way checks, still using only the
  check's own regex and the fixture, so the check still does not import what it checks: (1) a
  title that matches the regex must be flagged `cancelled` (no missed title cancellation), and
  (2) a flagged event must have a regex match in its title or its source description (no
  cancellation without evidence). The spec moved (description cancellations are now in scope),
  so the acceptance check was changed to match it instead of narrowing the feature to fit the
  old check. After the edit, `eval/check_enrich.py` passes and `python run.py all --offline
  --mock` gives 10/10 checks passed at the time (13 checks today).

## LLM-as-judge: NO-vs-EN summary agreement

The judge ran once, on run 1 of the v1 evaluation (its summaries and the hand labels belong to that
run); it was not rerun after the repairs, which did not change the prompt or the summaries'
pipeline. Since v2, an answer that is invalid in one order is counted as invalid, not as a
position flip; both judge files have 0 invalid answers, so their numbers stand.

Question: do `summary_en` and `summary_no` state the same facts, with nothing added in one of
them? (`harness/judge.py`, `python run.py eval --judge [--judge-model M]`.)

Prompt (system message, verbatim in `harness/judge.py` `JUDGE_SYSTEM` and in each result file):

```
You check translations of short event summaries.
You get two summaries of the same event: one in English and one in Norwegian (bokmål).
They must state the same facts. Compare them fact by fact: the type of event, date,
weekday, time, place, price or free entry, age limit or audience, what is served or
offered, and whether the event is cancelled.
Answer "disagree" if any such fact is in one summary but missing from the other, or if it
differs between them. Answer "agree" only if both state the same facts; different wording
or word order is fine.
Reply with ONLY a JSON object:
{"verdict": "agree" or "disagree", "reason": "<one short sentence naming the fact that differs, or 'same facts'>"}
```

User message (`harness/judge.py`, `messages`):

```
Summary 1 (<language>):
<text>

Summary 2 (<language>):
<text>
```

Temperature 0, JSON mode. Every pair is judged twice, English first and Norwegian first; the pair's verdict is
agree/disagree only if both orders say so, else "inconsistent". One Budget per judge run (200
turns, 250 000 tokens, 1800 s; used: 106 turns each; llama 27 028 tokens in 259 s, qwen
25 950 tokens in 276 s).

Inputs: 14 hand-made calibration pairs (`fixtures/eval/judge_calibration.json`: 5 that agree in
different words, 9 that differ in exactly one fact: date, time, venue, added price, added
extras, free vs paid, cancelled vs going ahead, audience, event type), and the 39 real pairs of
run 1 (`docs/eval/eval_real_x3.json`). The real pairs were also labelled by hand
(`fixtures/eval/judge_real_labels.json`, agent draft, 6 marked unsure): 23 agree, 16 disagree,
almost all disagreements being broken Norwegian that changes the meaning ("Næren kyrkogang" for
"Næren choir", "røtten" for "the railway's impact", "bakkemøte" for "baking course").

| | llama3.2:3b (`judge_llama3.2_3b.txt`) | qwen2.5:3b, judging itself (`judge_qwen2.5_3b.txt`) |
|---|---|---|
| calibration: disagreements caught (both orders) | 9/9 | 7/9 (EN first 7, NO first 9) |
| calibration: agreements accepted (both orders) | 2/5 | 4/5 |
| calibration: position flips | 0/14 | 3/14 |
| real pairs: agree / disagree / inconsistent | 1 / 21 / 17 | 27 / 4 / 8 |
| real pairs: "agree" per order (EN first / NO first) | 5 / 14 | 35 / 27 |
| real pairs vs hand labels: correct (both orders) | 11/39 | 24/39 |
| real: disagreements caught / agreements accepted | 10/16 / 1/23 | 4/16 / 20/23 |

**Result: no usable judge.** By hand, 23/39 real pairs agree (59 %); the qwen judge says 27/39
(69 %), the llama judge 1/39 (3 %). Neither is close enough to the hand labels to report a
summary-agreement number from it. What the calibration and the hand labels show, failure mode by
failure mode:

- **Leniency and self-preference (qwen judging qwen).** Calibration looked acceptable (7/9 caught),
  but on its own output it caught 4 of 16 real disagreements. It said "same facts" in both orders
  for "Hammer Teater's Dickens' A Christmas Carol" vs "Hammer Teaters A Kryssjarmønster"
  (`h_juleteatret`) and for "Næren choir" vs "Næren kyrkogang". The mistakes it accepts are the
  ones it made itself, so its own translations read as right to it. Made-up calibration pairs
  overstate how good a self-judge is.
- **The opposite of leniency (llama).** It treats any difference in wording as a different fact:
  "different event type (story vs. fortelling)" for "Christmas story" vs "julefortelling",
  "different verb form (cancelled vs avlyses)". It catches every planted disagreement (9/9)
  because it says "disagree" to nearly everything (accepted 2/5 agree pairs, 1/23 real ones).
- **Position bias.** Both judges answer differently depending on which summary comes first:
  qwen says "agree" to 35 real pairs with English first and 27 with Norwegian first (3 calibration
  flips); llama 5 vs 14 (17 of 39 real pairs inconsistent). Judging both orders is what exposes it.
- **Weak Norwegian of a 3B model.** llama: "different date (Christmas Eve instead of julaften)"
  (julaften is Christmas Eve, `s_religious`); qwen: "Summary 1 states the event is happening
  ('avlyses')" (avlyses means cancelled, `s_avlyst`).
- **Scope.** The judge compares the summaries with each other, not with the source: "Skiing event
  in Gjøvik" / "Skiing-arrangement i Gjøvik" agree with each other (hand label agree) and are both
  wrong. Faithfulness to the source would need another judge, or a human.

So the judge stays out of the offline check, and its numbers are reported as
evidence of judge failure modes, not as summary quality. The useful measurements are the hand
labels (still an agent draft: the 2026-12-01 review did not cover them): 16 of 39 Norwegian summaries in run 1 do not say what
the English one says. Options:
a larger or Norwegian-trained judge model, or a human check of `summary_no` (which the admin
page could support).

## Demo feedback: duplicates with differing times

**The point.** After the demo the lecturer asked for "a better system for handling duplicates":
the same event listed by two sources with different time information (one says 18:00, the other
18:00-19:00) must not show up twice. The opposite error matters as much: a false merge hides a
real event, which is worse than a duplicate.

**Baseline on real data** (`python -m harness.dupes_time --label baseline`, the real
dedupe + match + audit on both committed fixtures in an in-memory database, fixed placeholder
summaries instead of a model; `docs/eval/dupes_time_baseline.txt` / `.json`). Of 366 upcoming
items, 7 Hamar/Kulturradar pairs are plausibly the same event (title rule or a shared significant
title token, at most one day apart). The only time variant the real data contains is **start
only vs start+end** (Hamar always gives an end, Kulturradar never does): 3 same-day pairs, all 3
merged by `base` and published with the Hamar end (Juleteatret 18:00-20:00, Barnas jul 14:30,
Guttejente 19:00-20:15). The other 4 are different showings (other day, or the 12:00 vs 14:30
Barnas jul show, the one near miss, 150 min apart) and correctly stayed apart. Date-only,
different ends, doors vs show, multi-day and other-offset pairs do not occur in the fixtures,
so they are synthetic cases.

**Synthetic cases** (`fixtures/eval/cases.json` v3, 69 cases; earlier versions in archive/
(local, not in git): v2 `2026-11-30_220115_dupes_time_cases`, the first v3 `2026-11-30_221723_dupes_time_qa_cases`).
Seven must-merge groups `dt_*` (Hamar copy kept). Each case has a `time` label, the start/end
the PUBLISHED event shows (for a merged copy too), and each group the expected `time_conflict`
fields:

| group | Hamar copy | Kulturradar copy | published | time_conflict |
|---|---|---|---|---|
| `dt_lecturer` (the lecturer's example) | 18:00 | 18:00-19:00 | 18:00-19:00 | none |
| `dt_ends` | 17:00-18:00 | 17:00-18:30 | 17:00-18:00 | end |
| `dt_dateonly` | 13 Dec, date only | 16:00 | 16:00 | none |
| `dt_doors` | 19:00-21:30 | 17:30, "Dørene åpner 17.30, konserten starter 19.00." | 19:00-21:30 | start |
| `dt_doors_kept` | 18:00, "Dørene åpner 18.00, showet starter 19.30." | 19:30-21:00 | 19:30-21:00 | start |
| `dt_multiday` | 11 Dec 10-16 | 11-13 Dec | 11 Dec 10:00 - 13 Dec 16:00 | end |
| `dt_format` | 19:00+01:00 | 18:00Z | 19:00+01:00 | none |

Eight must-not-merge pairs: the lecturer's concert again 3 h later the same day and on the next
day (5 pairs); a second showing 90 min later with doors text whose time matches no other start
(`s_dt_ctrl_mjos_*`: 19:00 "Dørene åpner 18.30." + 20:30); a second showing 90 min later
without doors text (`s_dt_ctrl_plain_*`); and "Ingen innslipp etter at forestillingen har
startet." on two showings 75 min apart (`s_dt_ctrl_innslipp_*`). The daily series is also
covered by the real pair `h_juleteatret` / `k_juleteatret_1205` (next day's show).

**Before** (commit `b9f7999`, the code before this work, on the v3 set: the current
`harness/evaluation.py` with that commit's `match.py` loaded in-process;
`docs/eval/eval_mock_dupes_time_qa_before_head.txt`): 64/69 cases PASS, `time` 18/22; pairs
precision 1.0, recall 0.846 (11 of 13 gold pairs), groups 9/13, apart 13/13, mechanical failures
9. Neither doors group merged (cross-source allows 60 min); `dt_ends`, `dt_multiday` and the
doors groups recorded no conflict; `dt_multiday` published the one-day end, so days 12-13 of the
fair were not listed. The lecturer's example itself already merged and showed 18:00-19:00. (The
first run on the 61-case set, before the QA review, is
`docs/eval/eval_mock_dupes_time_before.txt`: recall 0.917, groups 9/12, 4 failures.) Three more
published-time defects outside the eval were found by `checks/check_dupes_time.py`
(`docs/eval/dupes_time_edges_old_vs_new.txt`): a timed copy merged with a date-only one got the
date-only copy's 23:59:59 as its end; a date-only kept copy lost its own multi-day end when it
took a timed start; and an end equal to the start (Hamar's Barnas jul writes 14:30-14:30)
blocked a real end from the other copy.

**QA found: the first doors rule hid second showings.** The first fix
(`docs/eval/eval_mock_dupes_time_after.txt`, 61 cases, all PASS) merged two listings 61-90 min
apart when either text merely contained a doors word. The independent QA review showed, with a synthetic test case, that it merged second showings: Hamar "Juleshow med Mjøsgutta" 19:00 ("Dørene åpner 18.30.") plus
Kulturradar's 20:30 show became one event at 19:00, so the 20:30 show disappeared. It also fired
the wrong way round, read "Ingen innslipp etter ..." as a doors phrase, and, because a copy
joins the first cluster it matches, paired copies across their exact twins for some input
orders. Our own controls had not caught it: each control sat next to a group whose complete
linkage already kept it apart, and none had doors text. QA also found that a date-only 13-15 Dec
copy merged with a timed 13 Dec copy was published for the 13th only, and that the `time` label
of a merged copy compared the copy's own input, which cannot fail (it was input-only before; it
now compares the published event).

**Fix** (`harness/stages/match.py`, README "Match stage"):
1. `doors_vs_show` is a **fallback pass** after normal clustering, only between events that
   are still alone in their cluster and match no other event of the day by any rule, and only
   for a pair that is each other's one and only candidate. Conditions: different sources, both
   times known, at most 90 min apart, the strict (`base`) title rule, a named compatible venue
   (no same-town fallback), and a **stated doors time** equal (±5 min) to the EARLIER copy's
   start: in the later (show) copy's text, or in the earlier copy's own text if that also names
   the later copy's start. The time is parsed after the phrase (`Dørene åpner 18.30`, `dørene
   åpner kl. 18:30`, `Døråpning: 18.30`, `doors open 6.30 pm`, `Doors: 18:30`, `Einlass 18:30`);
   no time, no merge. `innslipp` is no longer a doors word.
2. The published start/end (`_resolve_time`). Policy:
   - start: the kept copy's (most original source, `source_priority`), except that the doors
     time never wins over the show time (a kept doors listing publishes the show copy's start
     and end), and a date-only start gives way to the first timed copy's;
   - end: the start copy's; if it has none, the first copy (kept one first) whose end is after
     the start. A same-day date-only 23:59:59 and an end equal to the start are no end, and an
     end before the published start is dropped;
   - an event lasting several days is never shortened: if any copy ends on a later day than
     the start (multi-day), the latest such end is published. A same-day span can shrink:
     different ends on the start day keep the start copy's end (or, if it has none, the first
     copy's with an end after the start; recorded as `time_conflict`);
   - on a real disagreement between known values the merge entry gets `time_conflict:
     {"start"/"end": [published, other]}` (other = the dropped copy's value, or the kept
     copy's own value on the entry of the copy that replaced it), like `cancelled_conflict`. It
     is in `out/match.json` and in the decision `details` of `/api/admin/decisions`. A date-only
     start never conflicts.

**After** (`docs/eval/eval_mock_dupes_time_qa_after.txt`): 69/69 PASS, `time` 22/22, pairs
precision 1.0, recall 1.0 (13/13), groups 13/13 (both doors groups by `doors_vs_show`; all four
`time_conflict` labels met), apart 13/13, mechanical failures 0. The mock's constant "concert" scores 20/65 = 0.308 on the v3 set
after the 2026-12-01 label review (`docs/eval/eval_rescore_group_review_2026-12-01.txt`, made by `docs/eval/rescore_group_review_2026-12-01.py`; no model call). Real data: unchanged
(`docs/eval/dupes_time_after_qa.txt` and `.json` are byte-identical to the baseline).

**Regression.** `checks/check_dupes_time.py` (in `run.py all`) pins 55 cases on pure `match()`
calls: the doors-time parser (20 texts, including "Ingen innslipp etter ...", "Dørene åpner en
time før", an hour without "kl"); `doors_vs_show` with the time in the show copy's text
(Norwegian, English pm, German, ±5 min) or in the doors copy's text naming the show; apart for a
doors copy stating only its own time, no time, a non-matching time, "innslipp", QA's Mjøsgutta
pair both ways, a plain 90-min second showing, 91 min, one source, a missing or other venue, a
looser title, another day; QA's two input orders (19+19 and 20:30+20:30 by `base`); a copy with
a `base` match never taken; a kept doors listing publishing the show time; the published-time
rules including both multi-day-end cases; the 3 h and next-day controls. `checks/check_eval.py`
keeps precision and recall 1.0 on all 69 cases.

## Known limits

- The 47 v2 labels were drafted by the coding agent and reviewed by the group (both members) on
  2026-12-01 (`docs/eval-labels.md`): one label changed and the UNSURE rows were decided. The 22
  v3 cases and the judge hand labels are still agent drafts. Category labels remain judgement.
- 47 v2 cases (69 with v3) is small (44 in v1): one category miss moves accuracy by 2.3 points (1/43 judged; 2.6
  in v1), and the six merge groups
  give six gold pairs, so precision and recall 1.0 are coarse. The merge cases are the ones we
  knew about; the 345-item Kulturradar fixture certainly has others.
- Ticketmaster is not covered (no committed fixture). Only 4 English cases (47 v2 cases; the 22 v3 cases are all Norwegian), all synthetic.
- The mock always answers "concert" with fixed one-line summaries, so the offline check verifies
  the stages and the checker, not the model: summary-format checks only mean something in real
  runs.
- The format checks cannot judge content: a summary can be wrong in both languages ("Skiing
  event") and pass everything; only invented years are caught. The judge compares the two
  summaries with each other, not with the source.
- (v1 only) "On the public list" was a copy of the rule in `server.load_events`; v2 calls the
  server's own `server.listing`.
- The municipality map holds only places seen in the fixtures; a new town falls through to the
  source's own value ("unmapped") or, for Hamar kommune, the counted default. The new values are
  visible to users ("Sel" instead of "Otta"). `/api/events` keeps its shape; `/api/config` gained
  one key, `towns`.
- The postcode beats the venue: "Gymsalen på Brumunddal Ungdomsskole" at "Skolevegen 14, 2319
  Hamar" gets Hamar although the venue is in Brumunddal (Ringsaker), probably a wrong postcode at
  the source; the check lists such disagreements for a human.
- `event_id` is sha1(source_url | start). An item that used to arrive with a naive start now
  gets an offset, so its id changes and admin overrides keyed by the old id would come loose. No
  item in the committed fixtures has a naive start, so 0 today.
- Cancellation detection is rule-based and Norwegian/English only; the real fixtures contain no
  cancellation wording, so its false-positive rate on real text is untested.
- The redaction step is applied by the runner, as the sources do; the HTML/JSON parsing of the
  sources is not part of this harness (the probe checks cover it).
- Three runs at temperature 0.2 show low variance on this set; that is a sample, not a bound.
- (v3) `run.py eval` has its own Budget (`eval_budget` in `config/pipeline.yaml`, 90 turns);
  the mock run on 69 cases uses 63 turns, more than the 60 of a normal enrich run. The seven
  time-variant groups are synthetic (the real fixtures only have start-only vs start+end).
- (v3, QA round 2) `doors_vs_show` can still hide a real showing when a doors time happens to
  equal another showing's start: Hamar lists only the 19:30 show ("Dørene åpner 18.00."),
  Kulturradar lists only an 18:00 show of the same title at a compatible venue ("Hamar
  kulturhus" vs "Hamar kulturhus Storsalen"); the two merge into one event at 19:30 and the
  18:00 show is not listed. It needs each source to list only one of the two showings, at
  times exactly one doors gap apart (±5 min), with no other copy of either; none of the 7
  candidate pairs in the real fixtures is like that (`docs/eval/dupes_time_baseline.txt`), so
  we judge it unlikely, not impossible. The admin sees it as a `doors_vs_show` merge with
  `time_conflict.start` and can split it.
- Missed doors merges (the safe direction): a doors listing whose texts state no doors time, or
  which another rule already matched, stays a separate event (a possible duplicate); a
  doors/show pair across midnight is not merged (match only compares one Oslo day); "klokken
  18.30" and an hour without "kl" or am/pm ("Dørene åpner 18") are not read as times. am/pm
  forms ("doors open 6.30 pm", "6pm") are parsed. A "dd.mm." date after the phrase is
  skipped ("Dørene åpner 19.12. kl 18.00" is 18:00); "Dørene åpner 19.12" without "kl" or a
  dot still reads as 19:12.
- Existing behaviour, not new: `cross_source` merges any pair from different sources with the
  base (or cross) title rule and a compatible venue whose starts are at most 60 min apart, doors
  text or not, so two real showings 60 min apart, each listed by only one source, can merge.
