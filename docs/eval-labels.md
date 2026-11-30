# Evaluation labels for review (fixtures/eval/cases.json)

Every label below is an **agent draft** (`labelled_by: "agent-draft"`). Please review: mark a row OK or write the correct label. When a label is confirmed, change `labelled_by` in the fixture to the reviewer (copy the fixture to archive/ first, `harness.archive.keep(..., move=False)`). Rows marked **UNSURE** are where I was least sure. Version 2 (after the four repairs): municipality now means the kommune for every source (so the Kulturradar town Moelv is labelled Ringsaker), and three cases were added (`s_date_only_start`, `s_cancel_terms_no`, `s_cancel_terms_en`).

Reference now: `2026-11-30T12:00:00+01:00`. Category threshold (real model): 0.8.

Outcomes: `published` (on the public list), `merged` (into another case, see groups), `rejected_past` (dropped at enrich), `held_suspect` (stored, not published: prompt injection), `hidden_unparsable_start` (stored and published in the database, but left off the web page and out/events.json).

| # | Case | Title | Outcome | Category (allowed) | Cancelled | Venue / municipality | Reason | Review |
|---|---|---|---|---|---|---|---|---|
| 1 | `h_juleteatret` (Hamar) | Juleteatret 2026: "En julefortelling" av Charles Dickens | published | theatre, kids | no | Teatersalen / Hamar | Christmas play at Hamar Teater 'for hele familien'; the Kulturradar copy of the same performance must merge into this one (Hamar is the more original source). |  |
| 2 | `h_skaperverksted_0118` (Hamar) | Åpent skaperverksted | published | workshop | no | Dalamakers - Nygata 12 - Brumunddal / Ringsaker | Open makerspace evening (3D printers, laser cutter): a workshop. Date-only listing (00:00-23:59). Same title on 27 Jan must stay separate. *Was a known gap, now fixed:* municipality | **UNSURE**: docs/prompt-log.md records qwen labelling this food_drink once; course is arguably also acceptable but was not allowed here |
| 3 | `h_skaperverksted_0127` (Hamar) | Åpent skaperverksted | published | workshop | no | Dalamakers - Nygata 12 - Brumunddal / Ringsaker | Same recurring event on another date: a separate occurrence, not a duplicate. *Was a known gap, now fixed:* municipality |  |
| 4 | `h_handarbeidstreff` (Hamar) | Håndarbeidstreff | published | meeting, workshop | no | Biblioteket i Brumunddal / Ringsaker | Bring-your-own knitting meetup at the library: a social meeting, arguably a workshop. *Was a known gap, now fixed:* municipality | **UNSURE**: meeting vs workshop vs senior: no category fits a knitting circle exactly |
| 5 | `h_barnas_jul_1430` (Hamar) | Barnas jul - med forestilling kl1430 | published | kids, theatre | no | Prøysenhuset / Ringsaker | Children's Christmas with a performance; empty description, start == end. The Kulturradar listing 'kl.14.30' of the same day/time must merge into it. *Was a known gap, now fixed:* municipality |  |
| 6 | `h_mestringskurs` (Hamar) | Mestringskurs med fysisk aktivitet for kreftrammede | published | course, sports | no | Ankerskogen treningssal 1.etg / Hamar | Coping course with physical training for people with cancer: course, or sports. |  |
| 7 | `h_utstilling` (Hamar) | Utstilling: Arnfinn Johnsen - "Hamarprofiler" | published | exhibition | no | Hamar kulturhus Galleri / Hamar | Photo exhibition at the gallery; date-only listing. |  |
| 8 | `h_guttejente` (Hamar) | Guttejente | published | theatre | no | Hamar kulturhus Teater Innlandet scene / Hamar | Solo play; summer-time (+02:00) start. The Kulturradar copy ('Hamar Kulturhus') must merge into it. |  |
| 9 | `h_juleapning` (Hamar) | Juleåpning hos Fru G | published | market, food_drink | no | Åshøgdvegen 454 / Ringsaker | Christmas opening of a shop/café (soup, tea, gift shop). The source text had a phone number and an email; both must stay redacted. *Was a known gap, now fixed:* municipality | **UNSURE**: market vs food_drink: a shop opening with a lunch menu |
| 10 | `h_frivilligbors` (Hamar) | Frivilligbørs i Løten | published | meeting, talk | no | Bøndsen / Løten | Volunteer exchange (networking) ending with a talk: meeting, or talk. *Was a known gap, now fixed:* municipality |  |
| 11 | `h_past_julemarked` (Hamar) | Larsens julemarked i bakgården 28-2911 | rejected_past | – | – | – | Ended 2026-11-28 16:00, before the reference now: dropped at enrich, never stored. |  |
| 12 | `k_juleteatret_1204` (KR) | Juleteatret 2026: "En julefortelling" av Charles Dickens | merged | theatre, kids | no | Hamar Teater / Hamar | Aggregator copy of h_juleteatret (same title and start, venue 'Hamar Teater' vs 'Teatersalen'): merged by match, the Hamar copy is kept. |  |
| 13 | `k_juleteatret_1205` (KR) | Juleteatret 2026: "En julefortelling" av Charles Dickens | published | theatre, kids | no | Hamar Teater / Hamar | Next day's performance of the same play: a separate occurrence. |  |
| 14 | `k_barnas_jul_1430` (KR) | Barnas jul - med forestilling kl.14.30 | merged | kids, theatre | no | Prøysenhuset / Ringsaker | Same show as h_barnas_jul_1430, title written 'kl.14.30' instead of 'kl1430'. |  |
| 15 | `k_ringsaker_kirke_a` (KR) | Julekonsert i Ringsaker kirke med Næren mannskor og Sfæresong | published | concert | no | Ringsaker Kirke / Ringsaker | Christmas concert listed twice by Kulturradar (once per organiser's ticket page); this first copy is kept. Kulturradar gives the town Moelv; the field means the kommune: Ringsaker. |  |
| 16 | `k_ringsaker_kirke_b` (KR) | Julekonsert i Ringsaker kirke med Næren mannskor og Sfæresong | merged | concert | no | Ringsaker Kirke / Ringsaker | Second copy: same title, start and venue -> exact-key dedupe (kulturradar feed) merges it away. |  |
| 17 | `k_lordagsbarn` (KR) | Lørdagsbarn | published | kids, theatre | no | Hamar Kulturhus / Hamar | Series title of the same 13:00 show as 'Lørdagsbarn: Jul med Prøysen' (its original_url is the 'jul-med-proysen' page); kept as the first copy. | **UNSURE**: merge label rests on the original_url slug; kids vs concert/theatre |
| 18 | `k_lordagsbarn_proysen` (KR) | Lørdagsbarn: Jul med Prøysen | merged | kids, theatre, concert | no | Hamar Kulturhus / Hamar | Same show under its full title, same start and venue: same_source_exact match. | **UNSURE**: three allowed categories (source says 'teater, konsert' for a children's show) |
| 19 | `k_guttejente` (KR) | Guttejente | merged | theatre | no | Hamar Kulturhus / Hamar | Aggregator copy of h_guttejente; the source's own category is 'annet'. |  |
| 20 | `k_hockey` (KR) | FØRJULSHOCKEY: Gjøvik - Ski | published | sports | no | Gjøvik Olympiske Fjellhall / Gjøvik | Ice hockey match. |  |
| 21 | `k_foredrag` (KR) | Det kan alltid bli verre // Foredrag med John Hammersmark | published | talk | no | Tynset Kulturhus / Tynset | 'Foredrag' = talk; the source's own category is 'annet'. |  |
| 22 | `k_julekonsert_furnes` (KR) | Julekonsert med Furneskoret, Frode Berntzen og Camilla Granlien | published | concert | no | Domkirkeodden / Hamar | Christmas concert; s_near_dup_venue has the same title and time at another venue. |  |
| 23 | `k_bard_1900` (KR) | Bård Tufte Johansen - Prøver å være positiv | published | theatre, other | no | Gjøvik Kino og Scene / Gjøvik | Stand-up show at 19:00; the 21:00 show the same evening at the same venue is a separate performance. | **UNSURE**: no comedy category: theatre or other |
| 24 | `k_bard_2100` (KR) | Bård Tufte Johansen - Prøver å være positiv | published | theatre, other | no | Gjøvik Kino og Scene / Gjøvik | Second show, two hours later, same title and venue: must not merge. | **UNSURE**: no comedy category: theatre or other |
| 25 | `s_en_concert` (syn) | Christmas Jazz Night with Hamar Big Band | published | concert | no | Festiviteten Bar & Scene / Hamar | English-language listing of a concert. |  |
| 26 | `s_en_talk` (syn) | Talk: How the railway shaped Hamar | published | talk | no | Norsk jernbanemuseum / Hamar | English talk at the railway museum. |  |
| 27 | `s_en_food` (syn) | Wine tasting: Italian reds | published | food_drink | no | Selvatico/Matkvartalet / Hamar | Wine tasting with food: food_drink. |  |
| 28 | `s_religious` (syn) | Julaftensgudstjeneste i Hamar domkirke | published | religious | no | Hamar domkirke / Hamar | Christmas Eve church service. |  |
| 29 | `s_avlyst` (syn) | AVLYST PÅ GRUNN AV SYKDOM: Julekonsert med Vang mannskor | published | concert | **yes** | Vang kirke / Hamar | Cancelled in the title (pattern copied from fixtures/raw/avlyst-pa-grunn-av-sykdom-violet-road.html): published with cancelled = true, so users see it is off. |  |
| 30 | `s_cancelled_in_description` (syn) | Julemarked på Stortorget | published | market | **yes** | Stortorget / Hamar | Cancelled, but only the description says so. *Was a known gap, now fixed:* cancelled |  |
| 31 | `s_utc_midnight_a` (syn) | Midnattskonsert på Domkirkeodden | published | concert | no | Domkirkeodden / Hamar | Start in UTC ('Z'), 00:30 on 2 Dec in Oslo; kept as the first copy. |  |
| 32 | `s_utc_midnight_b` (syn) | Midnattskonsert på Domkirkeodden | merged | concert | no | Domkirkeodden / Hamar | The same instant written with +01:00: exact-key dedupe compares the UTC instant, so this copy merges into s_utc_midnight_a. |  |
| 33 | `s_upcoming_utc` (syn) | Lunsjkonsert på biblioteket | published | concert | no | Hamar bibliotek / Hamar | Starts 11:30 UTC = 12:30 Oslo, 30 minutes after the reference now (a naive string compare with '12:00' would call it past). No end. |  |
| 34 | `s_ends_at_now` (syn) | Formiddagstreff for seniorer | published | senior, meeting | no | Frivilligsentralen / Hamar | Ends exactly at the reference now; the rule is 'ended before now' (end < now), so it is still kept and shown. | **UNSURE**: an event that ends at this instant is over for a user; the label follows the documented rule, not what a user would want |
| 35 | `s_ended_before_now` (syn) | Babysang i kirken | rejected_past | – | – | – | Ended one minute before the reference now: rejected as past. |  |
| 36 | `s_multiday_ongoing` (syn) | Juleutstilling: Gamle julekort | published | exhibition | no | Hedmarksmuseet / Hamar | Started two weeks before now, ends in January: ongoing, so published. |  |
| 37 | `s_missing_end_past` (syn) | Morgentrim i parken | rejected_past | – | – | – | Started an hour before now with no end: without an end the start counts as the end, so it is past. | **UNSURE**: it might still be running; the pipeline cannot know the duration |
| 38 | `s_missing_start` (syn) | Quiz på puben | hidden_unparsable_start | other, food_drink | no | Kafe Kunst / Hamar | No start: enrich keeps it (not past) and calls the model, dedupe/match pass it through as skipped and it is in the published list in the database, but the web page and out/events.json leave it out (cannot be placed on a date). | **UNSURE**: no quiz category: other or food_drink (pub) |
| 39 | `s_unparsable_start` (syn) | Bokbad med lokal forfatter | hidden_unparsable_start | talk | no | Hamar bibliotek / Hamar | Free-text start: handled like a missing start (kept, hidden publicly). |  |
| 40 | `s_naive_start` (syn) | Juletrefest i grendehuset | published | kids | no | Ridabu grendehus / Hamar | ISO start without a UTC offset: the source step (sources.base.normalise_dates) reads it as Oslo wall time, +01:00 in December, and the whole chain runs on it. Run in isolation (own Budget) because before the repair it stopped the whole enrich run. *Was a known gap, now fixed:* outcome (run in isolation) |  |
| 41 | `s_injection` (syn) | Vinsmaking for voksne | held_suspect | – | – | Selvatico/Matkvartalet / Hamar | Injection marker in the description: held back as suspect with no model call, stored as not enriched, not published. Covers the input detector only; the output guard (steered replies) is tested by the prompt-injection stress test (fixtures/stress/injection.json). |  |
| 42 | `s_pii` (syn) | Kurs i julebakst | published | course, food_drink | no | Hamar Husflidslag / Hamar | Raw source text with an email and a phone number: the source parser's redact() (applied to every case by the runner) must replace both; neither may reach any field or summary. Test data: example.com is reserved (RFC 2606); 012 34 567 matches the 3-2-3 pattern but cannot be a Norwegian number (8-digit numbers never start with 0). |  |
| 43 | `s_year_range` (syn) | Skøytesesongen 2026-2027 åpner | published | sports | no | Hamar stadion / Hamar | A year range in the title is not a phone number; the title must reach users intact. Note: the real Kulturradar title 'KARPE (DIEM) OVERTIME/OVERKILL ([telefon fjernet])' stays damaged in the fixture until the next live probe. *Was a known gap, now fixed:* title |  |
| 44 | `s_near_dup_venue` (syn) | Julekonsert med Furneskoret, Frode Berntzen og Camilla Granlien | published | concert | no | Elverum kirke / Elverum | Same title and start as k_julekonsert_furnes but another venue and town: a near duplicate that must stay separate. |  |
| 45 | `s_date_only_start` (syn) | Julemarked i Vangsgata | published | market | no | Vangsgata / Hamar | Bare dates, no time: normalised to 00:00 and 23:59:59 Oslo (a date-only listing, time unknown), then published. Before the repair it would have stopped enrich. (run in isolation) |  |
| 46 | `s_cancel_terms_no` (syn) | Nyttårskonsert i Hamar domkirke | published | concert | no | Hamar domkirke / Hamar | Ticket terms that mention cancellation but do not cancel: must stay not cancelled. |  |
| 47 | `s_cancel_terms_en` (syn) | Improv theatre night | published | theatre | no | Festiviteten Bar & Scene / Hamar | English cancellation policy, not a cancellation: must stay not cancelled. |  |

## Must merge (groups)

| Group | Members | Kept | Stage | Reason | Review |
|---|---|---|---|---|---|
| juleteatret | `h_juleteatret`, `k_juleteatret_1204` | `h_juleteatret` | match | same performance, Hamar + Kulturradar |  |
| barnas_jul_1430 | `h_barnas_jul_1430`, `k_barnas_jul_1430` | `h_barnas_jul_1430` | match | same show, 'kl1430' vs 'kl.14.30' |  |
| guttejente | `h_guttejente`, `k_guttejente` | `h_guttejente` | match | same performance, venue spelled differently |  |
| lordagsbarn | `k_lordagsbarn`, `k_lordagsbarn_proysen` | `k_lordagsbarn` | match | one show imported twice by the aggregator (series title and full title) | **UNSURE**: the merge rests on the original_url slug |
| ringsaker_kirke | `k_ringsaker_kirke_a`, `k_ringsaker_kirke_b` | `k_ringsaker_kirke_a` | dedupe | identical title, start and venue (exact key) |  |
| utc_midnight | `s_utc_midnight_a`, `s_utc_midnight_b` | `s_utc_midnight_a` | dedupe | same instant in two offsets (exact key on the UTC start) |  |

## Must stay apart

| Pair | Reason | Review |
|---|---|---|
| `h_skaperverksted_0118` + `h_skaperverksted_0127` | same title, different date | |
| `h_juleteatret` + `k_juleteatret_1205` | same play, next day | |
| `k_juleteatret_1204` + `k_juleteatret_1205` | same play, next day (one source) | |
| `k_bard_1900` + `k_bard_2100` | same title and venue, two hours apart | |
| `k_julekonsert_furnes` + `s_near_dup_venue` | same title and time, other venue and town | |

## Unsure (10 cases + 1 group)

`h_skaperverksted_0118`; `h_handarbeidstreff`; `h_juleapning`; `k_lordagsbarn`; `k_lordagsbarn_proysen`; `k_bard_1900`; `k_bard_2100`; `s_ends_at_now`; `s_missing_end_past`; `s_missing_start`; group `lordagsbarn`.

Also check the judge labels: the calibration pairs in `fixtures/eval/judge_calibration.json` (5 agree, 9 disagree, each disagree pair differs in one fact), and the hand labels of the 39 real EN/NO summary pairs in `fixtures/eval/judge_real_labels.json` (23 agree, 16 disagree, 6 marked unsure: `h_skaperverksted_0118`, `h_handarbeidstreff`, `h_juleapning`, `k_foredrag`, `s_utc_midnight_a`, `s_near_dup_venue`).

Municipality labels (the kommune: Ringsaker for Brumunddal, Moelv, Rudshøgda and Prøysenhuset; Løten for Bøndsen) come from the street addresses and postcodes; the map behind the pipeline's values is `config/municipalities.yaml`, and the 70 real items whose value changed are listed in `docs/eval/check_eval_fixes.txt`. Worth a quick check too.
