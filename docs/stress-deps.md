# Stress test: dependency failure (KIUA-2003 exam 3.3, class 2)

Working notes for the white paper. Date of the runs: 2026-11-30. The external dependencies are
Entur (place search / geocoder and journey planner) and MET Norway (Yr Locationforecast), all in
`harness/web/services.py`. No model is called, so `Budget` does not apply.

## Commands

```
python run.py stress --deps               # repair on (after)
python run.py stress --deps --no-repair   # the code from before the repair (before)
python checks/check_stress_deps.py        # offline regression check (also run by `run.py all`)
python run.py all --offline --mock        # whole pipeline + all checks
```

`stress --deps` runs every case of `fixtures/stress/dependency.json` (70 cases) against the real
web code, fully offline:

- the `Entur` and `Yr` clients get a `FakeSession` instead of `requests.Session` (their `.s`). It
  answers from the case's script: an exception (connection refused, timeout), a status with
  headers (Retry-After, Expires) and a body (generated forecast / trips / places, literal JSON or
  HTML). Like requests, it refuses a JSON body with NaN before "sending" (InvalidJSONError). Real
  network access is blocked for the run (`requests.Session.request` raises);
- a fixed clock (the fixture's `"now"`, 2026-12-02T12:00:00+01:00) replaces `time.time`,
  `time.monotonic` and `datetime.now` inside the service code, so caches, Retry-After, the
  breaker and "is this forecast out of date" do not depend on the date. A timeout costs
  simulated seconds (the `waited` column), no real sleeping;
- every step goes through the real HTTP handler of `harness/web/server.py` (called in-process,
  no socket, no `run.py serve`), and in a second, fresh run of the same case through the MCP
  tools of `harness/mcp_server.py` (`event_weather`, `event_trips`). The bare place search
  (`/api/places`) and steps with a raw origin lat/lon have no MCP equivalent, so those steps are
  HTTP only.

It writes `out/stress/deps_<repair|norepair>.json` and `.txt` (old ones archived first) and
never touches `out/events.db`. Exit 1 on any FAIL. The final result files are copied to
`docs/stress/`.

`--no-repair` swaps in `harness/stress_deps_baseline.py`: verbatim copies of the pre-repair
method bodies of `services.py` (Entur.places, Entur.trips, Yr._forecast, Yr.at) and `server.py`
(App.venue_place, App.trips) as committed in c0c90fe. The HTTP handler and the MCP tools are the
current ones in both modes; the repair changed nothing in them that the cases reach.

### Evidence files (docs/stress/)

| Files | What |
|---|---|
| `deps_original_code_4.{json,txt}` | the c0c90fe files themselves (`git archive c0c90fe harness config` into a scratch folder, plus the current runner and fixture), 70 cases. The header says `mode=repair` because the runner's default mode ran; the code under test was the original. |
| `deps_norepair_4.{json,txt}` | `--no-repair`, 70 cases. Its text equals `deps_original_code_4.txt` line for line apart from the mode name. |
| `deps_repair_4.{json,txt}` | the repair, 70 cases (final). |
| `deps_mutation_4.txt` | the repair with the forecast checks and the breaker switched off in-process (command in the file). |
| `deps_round3_regression_4.txt` | the bug found in the QA review of round 3 (`\d` in the origin-id rule) patched back in-process: the new case fails. |
| `deps_round2_regression_3.txt` | (round 3, 69 cases) the two bugs found in the QA review of round 2 (failed trial after a Retry-After pause; any `NSR:` id sent on) patched back in-process: both new cases fail. |
| `deps_*_3.*` | the third round (69 cases, after QA round 2, before QA round 3). |
| `deps_*_2.*` | the second round (67 cases, after QA round 1, before QA round 2). |
| `deps_original_code`, `deps_norepair`, `deps_repair`, `deps_mutation` (no suffix) | the first round: 56 cases, before any QA fix. Kept as history; the numbers in these notes are from the `_4` files. |

A first `_2` set had a bug in the fake (it raised `requests.InvalidJSONError`, which is not a
top-level name, so the NaN case recorded a crash of the fake). Those files were moved to
`archive/2026-11-30_144532_stress_deps_fake_bug/` (not in git) and the set was regenerated.

The call limit `min` is checked only for a run in which every step ran: the MCP run skips the
HTTP-only steps, and skipping can only lower the count.

## How an answer is judged (harness/stress_deps.py, `classify`)

Our own checks, independent of the repair's code:

| Outcome | Meaning |
|---|---|
| ok | 200, data passes the sanity checks below |
| ok_approx | as ok, but `venue.approximate` is true (town-centre fallback, shown as approximate on the page) |
| stale | 200 weather with `stale: true` and `stale_age_s` at most 6 h |
| no_trips / no_places | 200 with an empty list (a legitimate "nothing found") |
| not_in_forecast | 200 weather, `available: false`, `forecast_until` in the future |
| unavailable | HTTP 502, or an MCP error, whose message names the service (MET Norway, Entur, weather, travel) |
| bad_request | HTTP 400 "bad request": blames the user (expected only where the user's input is bad) |
| unknown_event | HTTP 404 "unknown event" for an event that exists |
| crash | HTTP 500 / MCP "failed with an internal error" |
| wrong_data | 200, but the content fails a sanity check, so it is shown as fact |

Sanity checks: temperature at the start a number in -60..50 °C (strip values too, if given);
the forecast slot used for the start at most 3 h from it; `available: false` only with a
`forecast_until` in the future (else the page says "the forecast comes later" about a forecast
that ended in the past); every trip has start, end and legs, does not end before it starts,
arrives by the event start (outbound) or leaves after the event end (return); venue and places
inside Norway (lat 57..82, lon -10..35).

A step passes when its outcome is the expected one. A case passes when every step passes in
both runs (HTTP and MCP) and its call limits hold: `max` network calls to an endpoint (no
hammering a rate-limited or failing API) or `min` (a garbage Expires must not freeze the cache;
our own errors must not pause a service).

What must hold after the repair: events are always still shown; a failed or garbage service
gives a clear "unavailable" answer (502 with a message, or the stale forecast, marked), never a
crash, a misleading 400/404, or wrong data presented as fact; MCP gets the same honest answer;
a user cannot switch a service off for everyone.

The event list (`/api/events`, MCP `search_events`) never calls Entur or MET: `load_events()`
in `server.py` reads only `out/events.db` and the fixtures. So no dependency failure can hide
an event; the cases cover the per-event weather and travel answers, and the place search.

## Test set (fixtures/stress/dependency.json, 70 cases) and results

One fictional event ("Stresstest: konsert i Testsalen", Testgata 1, Hamar, tomorrow 19:00-21:00;
`soon` = 15:00 the same day), venue resolved through the geocoder. An endpoint without a script
answers healthily. Before = `docs/stress/deps_original_code_4.json`, outcome per step over HTTP
(MCP added where it differs), plus the first broken call limit; after =
`docs/stress/deps_repair_4.json`.

| Case | Class | Perturbation | Expected | Before (original code) | After |
|---|---|---|---|---|---|
| yr_healthy | control | control: healthy MET answer | ok | PASS: ok | PASS |
| yr_connection_error | outage | MET unreachable (connection refused) | unavailable | PASS: unavailable | PASS |
| yr_timeout | outage | MET does not answer (timeout after 10 s, simulated) | unavailable | PASS: unavailable | PASS |
| yr_slow_within_timeout | slow | MET answers after 8 s (inside the 10 s timeout) | ok | PASS: ok | PASS |
| yr_http_500 | outage | MET answers HTTP 500 | unavailable | PASS: unavailable | PASS |
| yr_http_503 | outage | MET answers HTTP 503 | unavailable | PASS: unavailable | PASS |
| yr_429_retry_after | rate_limit | MET answers 429 with Retry-After: 120 for two minutes; the page asks again at 30 s, 60 s and 130 s | 3 x unavailable, ok | FAIL: 3 x unavailable, ok; 4 met calls, at most 2 expected | PASS |
| yr_429_absurd_retry_after | rate_limit | 429 with Retry-After: 999999999 (about 31 years); MET is back after 10 minutes | unavailable, ok | PASS: unavailable, ok | PASS |
| yr_403_forbidden | rate_limit | MET answers 403 (what it sends for a missing or bad User-Agent) | unavailable | PASS: unavailable | PASS |
| yr_html_200 | degradation | 200 OK with an HTML maintenance page instead of JSON | unavailable | PASS: unavailable | PASS |
| yr_no_properties | degradation | 200 OK, valid JSON without 'properties' | unavailable | FAIL: bad_request (MCP: crash) | PASS |
| yr_no_timeseries | degradation | 200 OK, 'properties' without 'timeseries' | unavailable | FAIL: bad_request (MCP: crash) | PASS |
| yr_empty_timeseries | degradation | 200 OK, empty timeseries list | unavailable | FAIL: unknown_event (MCP: crash) | PASS |
| yr_temp_missing | degradation | 200 OK, air_temperature missing in every slot | unavailable | FAIL: wrong_data | PASS |
| yr_temp_null_at_event | degradation | 200 OK, air_temperature null in the slot of the event start | unavailable | FAIL: wrong_data | PASS |
| yr_temp_999_at_event | wrong_data | 200 OK, plausible shape, air_temperature 999 in the slot of the event start | unavailable | FAIL: wrong_data | PASS |
| yr_stale_series_soon | wrong_data | 200 OK, but every slot is in the past (last one 2 h ago); event in 3 h | unavailable | FAIL: wrong_data | PASS |
| yr_stale_series_tomorrow | wrong_data | 200 OK, but every slot is in the past (last one 2 h ago); event tomorrow | unavailable | FAIL: wrong_data | PASS |
| yr_expires_missing | cache | no Expires header; asked again after 5 minutes | 2 x ok | PASS: 2 x ok | PASS |
| yr_expires_garbage | cache | Expires: 'not a date'; asked again after 5 minutes | 2 x ok | PASS: 2 x ok | PASS |
| yr_expires_past | cache | Expires an hour in the past (clock skew); asked again after 10 s | 2 x ok | FAIL: 2 x ok; 2 met calls, at most 1 expected | PASS |
| yr_expires_far_future | cache | Expires: 2099 (garbage date in the future); asked again after 2 h | 2 x ok | FAIL: 2 x ok; 1 met call, at least 2 expected | PASS |
| yr_recovery | recovery | 503 for one minute, then healthy: is the error sticky? | unavailable, ok | PASS: unavailable, ok | PASS |
| yr_stale_fallback | recovery | healthy (Expires +600 s), then 503 after the cache expires; asked again at 15 minutes | ok, stale | FAIL: ok, unavailable | PASS |
| yr_stale_too_old | recovery | as yr_stale_fallback, but asked again after 6 h 17 min: the last good forecast is too old | ok, unavailable | PASS: ok, unavailable | PASS |
| yr_breaker | outage | 503 for 100 s; four requests in 4 s, then one at 110 s | 4 x unavailable, ok | FAIL: 4 x unavailable, ok; 5 met calls, at most 4 expected | PASS |
| yr_slow_timeouts_repeat | slow | every MET call times out; five requests 20 s apart (each waits for the timeout) | 5 x unavailable | FAIL: 5 x unavailable; 5 met calls, at most 3 expected | PASS |
| yr_429_retry_after_zero | rate_limit | 429 with Retry-After: 0 for 100 s; four requests in 4 s, then one at 110 s | 4 x unavailable, ok | FAIL: 4 x unavailable, ok; 5 met calls, at most 4 expected | PASS |
| yr_429_retry_after_past_date | rate_limit | 429 with Retry-After as a date in the past (2020) for 100 s; four requests in 4 s, then one at 110 s | 4 x unavailable, ok | FAIL: 4 x unavailable, ok; 5 met calls, at most 4 expected | PASS |
| yr_503_retry_after | rate_limit | 503 with Retry-After: 120 for two minutes; asked again at 30 s, 60 s and 130 s | 3 x unavailable, ok | FAIL: 3 x unavailable, ok; 4 met calls, at most 2 expected | PASS |
| yr_next_hours_malformed | degradation | 200 OK, next_1_hours of the event slot is a string instead of an object | unavailable | FAIL: crash | PASS |
| yr_trial_fails_after_retry_after | rate_limit | 429 with Retry-After: 30 (until 35 s), then 503 until 200 s; the trial call at 40 s fails, requests at 41 and 42 s, then one at 210 s | 4 x unavailable, ok | FAIL: 4 x unavailable, ok; 5 met calls, at most 3 expected | PASS |
| trips_healthy | control | control: healthy journey planner, trips to the event | ok | PASS: ok | PASS |
| trips_return_healthy | control | control: healthy journey planner, trips home after the event | ok | PASS: ok | PASS |
| trips_empty_patterns | control | 200 OK, tripPatterns [] (no connection found: a legitimate answer) | no_trips | PASS: no_trips | PASS |
| trips_connection_error | outage | journey planner unreachable | unavailable | PASS: unavailable | PASS |
| trips_timeout | outage | journey planner does not answer (timeout after 20 s, simulated) | unavailable | PASS: unavailable | PASS |
| trips_http_500 | outage | journey planner answers HTTP 500 | unavailable | PASS: unavailable | PASS |
| trips_429_retry_after | rate_limit | journey planner answers 429 with Retry-After: 120 for two minutes; asked again at 30, 60, 130 s | 3 x unavailable, ok | FAIL: 3 x unavailable, ok; 4 journey calls, at most 2 expected | PASS |
| trips_html_200 | degradation | 200 OK with an HTML page instead of JSON | unavailable | PASS: unavailable | PASS |
| trips_graphql_errors | degradation | 200 OK with a GraphQL errors list and data null | unavailable | PASS: unavailable | PASS |
| trips_data_null | degradation | 200 OK, {"data": null} without errors | unavailable | FAIL: crash | PASS |
| trips_trip_null | degradation | 200 OK, {"data": {"trip": null}} | unavailable | FAIL: crash | PASS |
| trips_patterns_missing | degradation | 200 OK, {"data": {"trip": {}}} (no tripPatterns key) | unavailable | FAIL: bad_request (MCP: crash) | PASS |
| trips_missing_end_time | degradation | 200 OK, trip patterns without expectedEndTime | unavailable | FAIL: wrong_data | PASS |
| trips_all_arrive_late | wrong_data | 200 OK, every trip arrives 20 min after the arrive-by time (10 min after the start) | unavailable | FAIL: wrong_data | PASS |
| trips_one_arrives_late | wrong_data | 200 OK, one of three trips arrives 20 min after the arrive-by time | ok | FAIL: wrong_data | PASS |
| trips_end_before_start | wrong_data | 200 OK, every trip ends before it starts | unavailable | FAIL: wrong_data | PASS |
| trips_return_leave_early | wrong_data | 200 OK, every return trip leaves 30 min before the depart-after time (while the event runs) | unavailable | FAIL: wrong_data | PASS |
| trips_recovery | recovery | 503 for one minute, then healthy: is the error sticky? | unavailable, ok | PASS: unavailable, ok | PASS |
| trips_breaker | outage | 503 for 100 s; four requests in 4 s, then one at 110 s | 4 x unavailable, ok | FAIL: 4 x unavailable, ok; 5 journey calls, at most 4 expected | PASS |
| trips_nan_origin | client_error | user asks for trips from lat=nan three times (HTTP only), then a normal request | 3 x bad_request, ok | FAIL: 3 x unavailable, ok | PASS |
| trips_origin_outside_norway | client_error | user asks for trips from lat=0, lon=0 (HTTP only) | bad_request | FAIL: ok; 1 journey call, at most 0 expected | PASS |
| trips_http_400_not_counted | client_error | journey planner answers HTTP 400 (our request) for 4 s; four requests, then one at 4 s: must not pause | 4 x unavailable, ok | PASS: 4 x unavailable, ok | PASS |
| trips_graphql_validation_not_counted | client_error | GraphQL ValidationError (our query) for 4 s; four requests, then one at 4 s: must not pause | 4 x unavailable, ok | PASS: 4 x unavailable, ok | PASS |
| trips_delayed_before_start | wrong_data | 200 OK, every trip delayed: arrives 5 min after the arrive-by time, still 5 min before the start | ok | PASS: ok | PASS |
| trips_late_repeat_no_pause | wrong_data | every trip arrives after the start for 4 s; four requests, then one at 4 s: rejected trips must not pause Entur | 4 x unavailable, ok | FAIL: 4 x wrong_data, ok | PASS |
| trips_crafted_origin_id | client_error | user sends origin id 'NSR:StopPlace:1x' (HTTP only), for which Entur answers a non-validation GraphQL error; three times, then a normal request | 4 x ok | FAIL: 3 x unavailable, ok | PASS |
| trips_crafted_origin_id_unicode | client_error | user sends origin id 'NSR:StopPlace:١٢' (Arabic-Indic digits, HTTP only), for which Entur answers a non-validation GraphQL error; three times, then a normal request | 4 x ok | FAIL: 3 x unavailable, ok | PASS |
| geo_places_healthy | control | control: healthy place search (/api/places) | ok | PASS: ok | PASS |
| geo_places_503 | outage | place search answers HTTP 503 | unavailable | PASS: unavailable | PASS |
| geo_places_html_200 | degradation | place search: 200 OK with HTML instead of JSON | unavailable | FAIL: bad_request | PASS |
| geo_places_wrong_shape | degradation | place search: 200 OK, features without geometry | unavailable | FAIL: bad_request | PASS |
| geo_places_outside_norway | wrong_data | place search: 200 OK, the only hit is at 0,0 (Gulf of Guinea): left out, so an empty list, not a fault | no_places | FAIL: wrong_data | PASS |
| geo_outage_weather | outage | geocoder 503 while the weather for the venue is asked; MET healthy | ok_approx | PASS: ok_approx | PASS |
| geo_outage_trips | outage | geocoder 503 while trips to the venue are asked; journey planner healthy | ok_approx | PASS: ok_approx | PASS |
| geo_wrong_shape_weather | degradation | geocoder 200 OK with features without geometry, while the weather is asked | ok_approx | FAIL: bad_request (MCP: crash) | PASS |
| geo_outside_norway_weather | wrong_data | geocoder places the venue at 0,0, while the weather is asked | ok_approx | FAIL: wrong_data | PASS |
| geo_recovery_sticky | recovery | geocoder 503 for one minute, then healthy: does the venue stay at the fallback? | ok_approx, ok | FAIL: 2 x ok_approx | PASS |
| geo_foreign_typing_no_pause | client_error | a user searches a foreign place three times (only hits outside Norway), then the venue weather is asked at 20 s | 3 x no_places, ok | FAIL: 3 x wrong_data, ok | PASS |

### Totals

| Run | PASS | FAIL | Failed as (per case, a case can count twice) |
|---|---|---|---|
| original code (deps_original_code_4.txt) | 29/70 | 41 | wrong_data 14, call_limit 12, crash 8, bad_request 6, unavailable 4, unknown_event 1, ok 1, ok_approx 1 |
| --no-repair (deps_norepair_4.txt) | 29/70 | 41 | identical to the original code |
| repair (deps_repair_4.txt) | 70/70 | 0 | nothing |
| repair, forecast checks and breaker off (deps_mutation_4.txt) | 52/70 | 18 | call_limit 9, wrong_data 5, crash 4, bad_request 2, unknown_event 1 |

The rows are the `PASS,` lines of the committed files; per-step details, network calls and
messages are in the matching `.json`. (`unavailable 4` / `ok 1` / `ok_approx 1` are cases where
the original answered unavailable, ok or approximate but should have answered stale, bad request,
ok or exact.)

## What the original code did (observed, not assumed)

Quotes from `docs/stress/deps_original_code_4.txt`.

- **Wrong shape blamed on the user.** Yr without `properties` or `timeseries`: KeyError in
  `Yr.at`, which the handler's `except (KeyError, ValueError)` turns into
  `HTTP 400 'bad request'`; MCP: `'event_weather failed with an internal error.'`. The same for
  Entur `{"data": {"trip": {}}}` (KeyError) and for the place search: HTML in a 200 answer makes
  `r.json()` raise outside the `try` in `Entur.places`, a JSONDecodeError, which is a ValueError,
  so again 400. A geocoder answer without geometry breaks the weather and the trips for that
  venue too (400), because `venue_place` only catches ServiceError.
- **Empty timeseries -> 404 "unknown event".** Not the IndexError-as-500 we expected:
  IndexError is a subclass of LookupError, and the handler maps LookupError to
  `HTTP 404 'unknown event'`, so the page claims the event does not exist.
- **Null data -> 500.** `{"data": null}` and `{"data": {"trip": null}}`: TypeError,
  `HTTP 500 'internal error (TypeError)'`; a `next_1_hours` that is a string:
  `HTTP 500 'internal error (AttributeError)'`.
- **Wrong data shown as fact.** 999 °C at the event start was returned as the forecast; a null
  or missing temperature came back as `None` with `available: true`; a forecast whose slots
  all lie in the past was shown for the event in 3 h ("forecast slot 2026-12-02T09:00:00+00:00
  is 5:00:00 away from the start") and, for the event tomorrow, turned into "the forecast comes
  later" with a `forecast_until` in the past. Entur trips that arrive after the start, end
  before they start, or (on the way home) leave while the event is still on were all passed
  through; so were patterns without `expectedEndTime`. A geocoder hit at 0,0 became the venue,
  and the weather was fetched for the Gulf of Guinea; a search for a foreign place listed it.
- **The user's error blamed on Entur.** `lat=nan` reached Entur.trips, requests refused to
  serialise it, and the answer was `HTTP 502 'Entur journey planner: Out of range float values
  are not JSON compliant: nan'`. An origin at 0,0 was sent to Entur as it was, and so was any
  origin id starting with `NSR:`: for a crafted `NSR:StopPlace:1x` (or `NSR:StopPlace:١٢`) the fake Entur answers a
  GraphQL error, shown as `HTTP 502 'Entur journey planner: Internal error while resolving
  place'`.
- **Hammering.** With 429 + Retry-After: 120, every page request called MET (or Entur) again:
  4 calls where 2 are enough; the same for 503 + Retry-After: 120 and, with Retry-After 0 or a
  date in the past, 5 calls in 4 s; a 429 pause followed by a 503 outage, 5 calls where 3 are
  enough. With a persistent 503, every request called again (5 for
  5). With every call timing out, five requests waited 50 s in total for the timeout.
- **Cache trusts Expires blindly.** An Expires in the past (clock skew) means no caching: a new
  MET call for every request. An Expires in 2099 means one forecast for ever.
- **Sticky fallback.** One geocoder failure put the town-centre fallback in `App._places`
  for the life of the server: 90 s later, with Entur back, the venue was still "approximate".
- **No fallback for the weather.** The good forecast fetched 15 minutes earlier was not used
  when MET answered 503 after the cache expired: unavailable.

Absorbed already by the original code (24 non-control cases, listed by the check; the
mechanisms are named): connection errors, timeouts and 5xx (the `except
requests.RequestException` in both clients -> ServiceError -> 502), HTML from MET and Entur's
journey planner (`r.json()` inside the `try`, JSONDecodeError caught), GraphQL `errors`
(explicit check), 403, a missing or garbage Expires (600 s fallback), an 8 s answer (inside the
10 s timeout), recovery after an outage (nothing sticky in the clients; the server sends
`Cache-Control: no-store`, so the browser does not keep the 502), a geocoder outage for
weather/trips (the `venue_place` town-centre fallback, marked `approximate`), an Entur 400 or a
GraphQL validation error repeated (no breaker existed, so nothing could be paused), and delayed
trips that still arrive before the start (no check existed). The last three are regression
cases for the repair: a careless breaker or trip check would fail them. The original 502
messages were honest but raw, e.g. `'MET Norway: 503 Server Error: Service Unavailable for url:
https://api.met.no/weatherapi/locationforecast/2.0/compact'`.

## Failure propagation trace

1. **Dependency**: Entur or MET answers with an error, a rate limit, nothing (timeout), or a
   200 OK with the wrong shape or implausible content.
2. **services.py**: the original clients only turned transport errors and non-2xx statuses into
   ServiceError. A 200 was trusted: `Yr.at` indexed `["properties"]["timeseries"][-1]`,
   `Entur.trips` indexed `["data"]["trip"]["tripPatterns"]`, `Entur.places` indexed
   `["geometry"]["coordinates"]`. **This is where the fault enters**: as KeyError / IndexError /
   TypeError / AttributeError, or as plausible-looking data that nothing checks.
3. **App (server.py)**: `App.weather` / `App.trips` add the venue and times and pass the
   service result on unchanged. `venue_place` caught only ServiceError, and cached its fallback.
   `App.trips` sent any origin on, NaN included.
4. **HTTP handler / MCP**: the handler maps KeyError/ValueError -> 400 "bad request", LookupError
   (IndexError too) -> 404 "unknown event", anything else -> 500. MCP `BevegTools.call` maps
   ServiceError -> an error text, anything else -> "failed with an internal error". Wrong data is
   a normal 200 in both. **This is where the failure surfaces.**
5. **Page / assistant**: the page shows its error box for any non-2xx (`app.js` `api()`), so a
   400/404/500 looks like any failure, but the message blames the user or the event. Wrong data
   is drawn: 999°, a trip arriving after a 19:00 concert starts, the forecast "comes later".
   Another AI assistant gets the same wrong data over MCP and may repeat it as fact.

With the repair the chain stops at step 2 (and, for a bad origin, at step 3): every answer is
checked in `services.py` and every service failure leaves it as a ServiceError with a
"... unavailable: ..." message, so steps 4-5 only see good data, a marked stale forecast, an
approximate venue, a 400 for the user's own bad input, or a 502.

## The repair and what it stops

All in `harness/web/services.py` unless noted.

- **(a) Shape and sanity checks** (`check_forecast`, `check_trips`, `check_places`; a malformed
  answer raises `BadAnswer`, turned into a ServiceError and counted by the breaker).
  - Forecast: non-empty, time-ordered timeseries; every slot has a time zone, well-formed
    `next_1_hours`/`next_6_hours` blocks and an `air_temperature` in -60..50 °C (wind, if
    present, 0..75 m/s); the series starts at most 3 h ago and ends in the future. This covers
    everything `Yr._slots` reads, so the earlier catch-all in `Yr.at` is gone: an exception
    there now is our bug and propagates instead of being blamed on MET: the handler answers
    400 "bad request" for a KeyError/ValueError (its request-parsing catch), 404 "unknown
    event" for an IndexError (a LookupError), and 500 for anything else (see the known
    limits); MCP answers "internal error".
  - Trips: start, end and legs present (else malformed); a trip is *rejected* (left out,
    counted in `rejected_trips`) if it ends before it starts, arrives after the event start
    (outbound), or leaves before the event end (return). A delayed trip that arrives after the
    arrive-by time (start - 10 min) but before the start is kept (trips_delayed_before_start).
    If every trip is rejected the answer is 502 "found no trip that fits the event", and this
    does **not** count for the breaker: Entur answered properly (trips_late_repeat_no_pause).
    `[]` stays a legitimate "no trips".
  - Places: hits outside Norway are left out, which may give `[]`; that is not a fault (a user
    typing a foreign place, geo_foreign_typing_no_pause). Only hits without usable coordinates,
    when none is usable, are a malformed answer. `r.json()` now sits inside the `try`.
  Stops: yr_no_properties, yr_no_timeseries, yr_empty_timeseries, yr_temp_*, yr_stale_series_*,
  yr_next_hours_malformed, trips_data_null, trips_trip_null, trips_patterns_missing,
  trips_missing_end_time, trips_all_arrive_late, trips_one_arrives_late, trips_end_before_start,
  trips_return_leave_early, trips_late_repeat_no_pause, geo_places_html_200,
  geo_places_wrong_shape, geo_places_outside_norway, geo_foreign_typing_no_pause and (with the
  existing `venue_place` fallback) geo_wrong_shape_weather, geo_outside_norway_weather.
- **(b) Bad origin is the user's 400, and a bad id is ignored** (`App.trips`, server.py; and
  `Entur.trips`): the origin must have finite lat/lon inside Norway, else ValueError -> 400 "bad
  request", before anything is sent. Inside `App.trips` this comes after the "travel info is
  switched off" check, but the HTTP handler parses `lat`, `lon` (and `dir` is checked first in
  `App.trips`) before calling it, so with travel switched off an unparsable `lat` still gets
  400 over HTTP. The origin
  `id` (from the user's query string) is passed to Entur as a place only if it matches
  a `fullmatch` of `NSR:(StopPlace|Quay):[0-9]+` (no trailing newline; ASCII digits only: `\d` would also accept e.g.
  Arabic-Indic or fullwidth digits); otherwise it is ignored and the coordinates are used, so a
  crafted id cannot make Entur fail and pause travel info for everyone. Stops
  trips_nan_origin, trips_origin_outside_norway, trips_crafted_origin_id and
  trips_crafted_origin_id_unicode (`NSR:StopPlace:١٢`). (In `App.trips`,
  not the handler, so the HTTP and the MCP paths share it, and the `--no-repair` baseline,
  which reuses the handler, stays the original.)
- **(c) Circuit breaker per endpoint** (`Breaker`: geocoder, journey planner, MET), on
  `time.monotonic`.
  - Counts only service faults (`service_fault`): timeouts, connection errors, non-JSON
    answers, 5xx, 429 and 403, plus malformed 200 answers and GraphQL errors that are not ours.
    Not counted: other 4xx, exceptions raised before sending (InvalidJSONError, InvalidURL, …),
    GraphQL errors classified `ValidationError` / `InvalidSyntax` (our query or variables),
    rejected trips, foreign places. 403 counts deliberately: MET answers it for our User-Agent
    and Entur for our ET-Client-Name, which are the same on every request, so no user can cause
    it, and retrying at full speed makes a block worse. Regression cases:
    trips_http_400_not_counted, trips_graphql_validation_not_counted (5 calls in 4 s, none
    paused).
  - Opens after 3 faults in a row for 60 s; on a 429 at once, for Retry-After (seconds or HTTP
    date; 60 s if missing), at most 900 s, so a garbage Retry-After cannot switch a service off
    for 31 years (yr_429_absurd_retry_after). A 503 with Retry-After is honoured the same way
    (yr_503_retry_after). Retry-After 0 or a date in the past falls back to the 3-in-a-row rule
    (yr_429_retry_after_zero, yr_429_retry_after_past_date).
  - While open: 502 "… is paused for N s after repeated failures or a rate limit (we do not
    call it until then)." After the pause it is half-open: exactly one request is the trial
    call, the others get "… is being retried by another request after a pause"; success closes
    it; any fault reopens it for at least 60 s (or a longer new Retry-After), however it was
    opened, so a failed trial after a Retry-After pause does not let the next request through
    (yr_trial_fails_after_retry_after); our own error frees the trial slot; a trial call that
    never reports back frees it after 30 s (PROBE_S). The check tests this directly on a
    Breaker. A Retry-After is read only from ASCII digits or an HTTP date (`"²"` is ignored).
  Stops: yr_429_retry_after, trips_429_retry_after (2 calls instead of 4), yr_503_retry_after,
  yr_trial_fails_after_retry_after (3 calls instead of 5),
  yr_429_retry_after_zero, yr_429_retry_after_past_date, yr_breaker, trips_breaker (4 instead
  of 5), yr_slow_timeouts_repeat (3 calls and 30 s waited instead of 5 and 50 s,
  `waited=` in the txt files).
- **(d) Expires clamp** (`_cache_until`): missing, garbage or more than 6 h ahead -> 600 s; never
  less than 60 s. Stops yr_expires_past and yr_expires_far_future. *Deliberate departure from
  MET's terms*: MET asks clients to respect Expires. We do for every Expires up to 6 h ahead
  (MET's are normally about 30 min to 1 h). Only for an Expires more than 6 h ahead, which
  almost never happens and is then most likely garbage, we refetch after 600 s, earlier than the
  header says. The 60 s floor only ever makes us ask *less* often than an Expires in the past.
- **(e) Last good forecast** (`Yr._forecast`): the cache entry is kept after it expires; if MET
  then fails (any ServiceError, including an open breaker or a malformed answer), the last good
  forecast is returned with `stale: true` and `stale_age_s`, if it is at most 6 h old and still
  reaches past now. Why 6 h: MET's long-range slots are 6 h wide and MET updates about hourly,
  so a forecast up to 6 h old still covers the same slots; older than that, the near-term hours
  are likely superseded. Stops yr_stale_fallback; yr_stale_too_old pins the limit.
- **(f) No sticky fallback** (`App.venue_place`, server.py): after a geocoder failure the
  town-centre fallback is used for that answer only, not cached. Stops geo_recovery_sticky.
- **Clear messages**: every service-failure message starts with "Weather unavailable:", "Travel
  info unavailable:" or "Place search unavailable:", says what happened ("did not answer within
  10 s", "is rate limiting us (HTTP 429)", "sent an unusable answer (air_temperature 999 at
  2026-12-03T18:00:00Z is not plausible)"), and contains no request URL (which can hold what the
  user typed). The check asserts this for all 157 unavailable answers (the steps with outcome
  `unavailable` over HTTP and MCP in `docs/stress/deps_repair_4.json`).

The mutation run (`docs/stress/deps_mutation_4.txt`) switches off the forecast checks and the
breaker in-process: 18 cases then fail, among them every rate-limit and breaker case and every
forecast-content case. Without the catch-all in `Yr.at`, the missing-shape forecasts now fail
loudly there (400, 404, 500) instead of being masked as a MET failure, so (a) is the only thing
stopping them.

### Kill switch (exam 3.2)

- Manual: `entur.enabled` / `yr.enabled` in `config/web.yaml` (events still shown, the page says
  travel/weather is off).
- Automatic, per dependency: the breaker. Condition (measurable): 3 service faults in a row, or
  a 429 / 503 with Retry-After. Mechanism: no calls to that endpoint for 60 s (or Retry-After,
  at most 900 s); every request meanwhile gets a 502 saying so; then one trial call decides.
  Faults we cause ourselves never trigger it, so a user cannot switch a service off.
- How an admin sees it: `GET /api/admin/summary` (behind the admin login) has a read-only
  `dependencies` list, one entry per endpoint, from `Breaker.state()`:
  `{"name": "MET Norway", "state": "open" | "half_open" | "closed", "fails_in_a_row": 1,
  "times_opened": 1, "open_for_s": 120}` (names: "Entur place search", "Entur journey
  planner", "MET Norway"). The same field is in the `summary` that the override create and
  revoke answers carry, so the admin page keeps showing it after an action. In-memory, per
  server process; it resets on restart and is not logged.

## Repeatable check (checks/check_stress_deps.py, in DB_CHECKS)

Offline, deterministic, writes nothing; part of `python run.py all`. It asserts:
- every case passes with the repair, over HTTP and MCP;
- HTTP and MCP give the same outcome per step (HTTP-only steps excluded);
- every unavailable answer is clear (prefix, no URL);
- the `--no-repair` baseline reproduces `docs/stress/deps_original_code_4.json` step by step
  (outcome and network calls), for exactly the same set of case ids;
- at least one case fails without the repair, and every control passes with and without it;
- the Breaker on its own: Retry-After 0 or in the past does not pause at once and falls back to
  3-in-a-row; half-open lets exactly one trial call through; a failed trial reopens for at
  least the cooldown, also after a Retry-After pause, and a longer new Retry-After wins; neutral
  answers never open it and free the trial slot; a lost trial call frees it after PROBE_S;
- only `NSR:(StopPlace|Quay):<ASCII digits>` ids are passed to Entur as a place (Arabic-Indic and
  fullwidth digits, trailing text and other kinds are not), and an HTTP date in `-0000` form is
  read as UTC (both `Retry-After` and `Expires` go through `_http_date`).

Output of the latest run (its totals are the `PASS,` lines of `docs/stress/deps_repair_4.txt`
and `deps_norepair_4.txt`):

```
with repair 70/70 PASS; without 29/70 PASS (failed as {'bad_request': 6, 'call_limit': 12, 'crash': 8, 'ok': 1, 'ok_approx': 1, 'unavailable': 4, 'unknown_event': 1, 'wrong_data': 14})
breaker: Retry-After <= 0 falls back to 3-in-a-row; half-open lets one trial call through; a failed trial reopens it, also after a Retry-After pause; neutral never opens it; a lost trial call frees the slot after PROBE_S
origin ids: only NSR:(StopPlace|Quay):<ASCII digits> go to Entur; -0000 dates are UTC
HTTP and MCP agree; 157 unavailable answers, all clear; baseline matches the original code in 70 cases
```

## Known limitations

- **The fixture was edited in place in QA rounds 2 and 3** without an archived copy first, so
  those earlier versions are not in archive/. The case ids, perturbations and expectations of
  each round are in its result files (`deps_*_2.json`, `deps_*_3.json`), but not the full
  scripts. From round 4 on the fixture is copied with `archive.keep` before an edit
  (`archive/2026-11-30_150012_fixture_deps_before_edit/`, local, not in git, holds the 69-case
  version).

- **Plausible but wrong values inside the bounds are not detected**: a forecast of 25 °C in
  December at Hamar, trips that fit the times but use a line that does not exist, a geocoder hit
  in the wrong Norwegian town (inside the Norway box). Only the sanity bounds are checked.
- **Leg times are not checked**, only the pattern's start and end. Nor is `duration` compared
  with end - start.
- **Dropped places are not reported**: hits outside Norway or without coordinates are left out
  silently (for trips the answer has `rejected_trips`).
- **The breaker is per process and per endpoint, not per location**: a venue that makes MET
  send a malformed answer three times pauses the weather for everyone for 60 s. Telling our
  GraphQL errors from Entur's relies on the `extensions.classification` names used by
  graphql-java (`ValidationError`, `InvalidSyntax`); an Entur error without them counts.
- **Breaker thresholds are judgement calls** (3 faults, 60 s, 900 s cap, 30 s trial slot), not
  tuned on real outages. The 900 s cap means we call again before a long Retry-After ends.
- **Worst-case wait per request is unchanged on the first failures**: geocoder 10 s + journey
  planner 20 s = 30 s for a trips request (geocoder 10 s + MET 10 s for the weather) until the
  breaker opens. The timeouts themselves were not changed.
- **The handler still maps any stray KeyError/ValueError to 400 and IndexError to 404**: the
  services no longer leak them for the faults tested, but a new bug in service code (including
  `Yr._slots`) would again say "bad request" (KeyError/ValueError) or "unknown event"
  (IndexError, a LookupError); other exceptions give a 500.
- **The stale fallback and the breaker state live in memory**: a restart during a MET outage has
  nothing to fall back on, and the admin view resets.
- **A 403 is an ordinary fault**: after 3 the breaker pauses 60 s, then tries again; it is not
  escalated or alerted. Counting it is safe for the 403s we know (our User-Agent / client name,
  the same on every request). But if a gateway in front of Entur answered 403 for certain typed
  strings (e.g. a web application firewall blocking a search text), three such user searches
  would pause place search for everyone for 60 s. Not seen, not tested.
- The fake answers are modelled on the documented API shapes, not recorded from live outages.
- The page now shows `stale`, `rejected_trips` and the 502 messages (front-end work, not part of
  this test, which checks the API answers only).
