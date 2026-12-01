# SPEC

## Problem
Event information in Innlandet is scattered across municipal sites, venues
and PDFs, mostly in Norwegian only. People miss events, especially
newcomers and visitors who do not know where to look.

## Users
Youth (13–21) and pensioners (67+) in Innlandet. Norwegian and English from
the start. (First version: students in Hamar; widened to everyone in
Innlandet and visitors in meeting 4, see docs/meetings/; narrowed to these
two groups on 2026-11-18, when the Beveg page was rebuilt for them.)

## Definition of success (binary-checkable)
The workflow is correct when every stage check exits 0. The table below lists
the three course checks in `eval/`. Each is independent of the code it tests:
it reimplements its own patterns rather than importing them, and it compares
output against the committed fixture. `python run.py all` runs 13 checks in
total: these 3 and the 10 in `DB_CHECKS` in `run.py` (in `checks/`).

| Stage | Run | Check |
|---|---|---|
| Probe | `python run.py probe` (or `--offline`) | `python eval/check_probe.py` |
| Enrich | `python run.py enrich [--mock]` | `python eval/check_enrich.py` |
| Dedupe | `python run.py dedupe` | `python eval/check_dedupe.py` |

What the checks verify:

1. **Extraction is complete and well-formed** (`check_probe.py`):
   at least 20 items; every item has a non-empty title, a source URL under
   `hamar.kommune.no/kulturkalender/`, and an ISO-8601 start with a timezone;
   a known venue (Teatersalen) is present; at least 3 raw HTML pages are saved
   and contain no API key.
2. **Every event is traceable and faithful** (`check_enrich.py`):
   at least 5 events; every `source_url` exists in the fixture; every year
   mentioned in a summary appears in the source text; `category` is one of
   the fixed list; `summary_en` and `summary_no` are non-empty.
3. **Rules done in code are applied** (`check_enrich.py`): no event that has
   already ended is kept; a title that says avlyst/cancelled must be flagged,
   and a flagged event must have the word in its title or source description.
4. **No event is duplicated** (`check_dedupe.py`, task 003): no two output
   events share (normalised title, start instant in UTC, normalised venue);
   output count equals the number of unique keys in the input; synthetic
   boundary cases (same instant with another UTC offset, different date,
   different venue) are handled.
5. **No personal data** (all three checks): no email address or Norwegian
   phone-number pattern in titles, venues, addresses, descriptions,
   schedules or summaries.
6. **Every run is bounded and recorded** (`check_enrich.py`): `out/run.json`
   names the model and temperature, and the budget recorded a `stop_reason`.

## Since Compulsory 2
Built since: more sources, a fuzzy match stage, the Beveg web page with
travel (Entur) and weather (Yr), an admin page and an MCP server (README.md:
"Match stage", "Ticketmaster source", "Kulturradar source", "Demo web page",
"MCP server"). Category correctness is now measured on a labelled set
(docs/evaluation.md: 0.899 lenient mean on v2 with qwen2.5:3b); an
LLM-as-judge for `summary_no` vs `summary_en` was tried and found unusable.
Safe operation and the kill switch: docs/safe-operation.md. Stress tests:
docs/stress-injection.md, docs/stress-deps.md.
