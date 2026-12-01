"""Regression check for duplicates with differing times (demo feedback).
Exit 0 = PASS, exit 1 = FAIL. Pure match() calls on small synthetic lists:
no model, no database, writes nothing. The labelled eval set
(fixtures/eval/cases.json, groups dt_*) covers the variants end to end;
this pins the edges, including the QA findings on the first doors rule.

1. doors_vs_show is a fallback pass and needs a STATED doors time equal
   (+-5 min) to the earlier copy's start: in the show copy's text, or in the
   doors copy's own text that also names the show time. A second showing
   61-90 min later stays apart with or without doors text (QA: "Juleshow med
   Mjøsgutta" 19:00 "Dørene åpner 18.30" + 20:30), as do a doors phrase
   without a time, a doors time that does not match, "Ingen innslipp etter
   ...", 91 min, one source, a missing / other venue, a looser title, another
   day. A copy with a base match is never taken (QA's orderings H19 doors,
   H20:30 doors, K20:30, K19 and reversed pair 19 with 19, 20:30 with 20:30).
   If the kept copy is the doors listing, the show time is published.
2. Published start/end (_resolve_time): a known end over none (both
   directions of the lecturer's 18:00 vs 18:00-19:00, no conflict); a
   date-only same-day 23:59:59 is no end; an end equal to the start is none;
   an end before the published start is dropped (published end None);
   different same-day ends keep the kept copy's (time_conflict end); a
   multi-day span is never shortened: a multi-day end wins over a one-day end (time_conflict end),
   also when a date-only multi-day kept copy takes a timed start.
3. The controls stay apart: 3 h apart the same day, consecutive days.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from harness.stages.match import clock_times, doors_times, match  # noqa: E402

PRIO = ["hamar_kommune", "kulturradar"]
n = 0


def ev(src, url, start, end=None, title="Vinterkonsert med Mjøsbandet", venue="Hamar kulturhus",
       desc=""):
    return {"title": title, "start": start, "end": end, "venue": venue, "source_id": src,
            "source_url": f"https://synthetic.invalid/check/{url}", "description": desc,
            "municipality": "Hamar"}


def run(*events):
    kept, rep = match(list(events), PRIO)
    return kept, rep["merged"]


def apart(why, *events):
    global n
    kept, merged = run(*events)
    assert len(kept) == len(events) and not merged, f"{why}: merged {merged}"
    n += 1


def one(why, *events, rule=None):
    global n
    kept, merged = run(*events)
    assert len(kept) == 1, f"{why}: expected one event, got {len(kept)}"
    if rule:
        assert merged[0]["rule"] == rule, f"{why}: rule {merged[0]['rule']}"
    n += 1
    return kept[0], merged


def K(url, start, end=None, **kw):
    return ev("kulturradar", url, start, end, **kw)


def H(url, start, end=None, **kw):
    return ev("hamar_kommune", url, start, end, **kw)


# 0. the time parser
for text, want in [("Dørene åpner 18.30.", [1110]), ("dørene åpner kl. 18:30", [1110]),
                   ("Døråpning: 18.30", [1110]), ("Doors open 6.30 pm", [1110]),
                   ("Doors: 18:30", [1110]), ("Einlass 18:30", [1110]),
                   ("Dørene åpnes kl 18", [1080]), ("Dørene åpner en time før.", []),
                   ("Dørene åpner 18", []), ("Ingen innslipp etter at forestillingen har startet.", []),
                   ("Innslipp 18.30", []), ("Billetter 250 kr. Dører åpner 19.00", [1140]),
                   # QA round 2: a date right after the phrase is not a time
                   ("Dørene åpner 19.12. kl 18.00", [1080]), ("Dørene åpner 19.12 kl 18.00", [1080]),
                   ("Dørene åpner 19/12 kl. 18:00", [1080]),
                   ("Dørene åpner 19.12.2026 kl 18.00", [1080]),
                   ("Dørene åpner 18.30. Konserten starter 19.00.", [1110]),
                   # final QA: "18.30." is a time and a full stop, not a date (no month 30)
                   ("Dørene åpner 18.30. 19.30: konsertstart", [1110]),
                   ("Dørene åpner 18.30.\n20.00 Konsert", [1110]),
                   ("Dørene åpner 18.30. 2 timer", [1110])]:
    assert doors_times(text) == want, f"doors_times({text!r}) = {doors_times(text)}, want {want}"
    n += 1
assert clock_times("Dørene åpner 17.30, konserten starter 19.00.") == [1050, 1140]

# 1. doors vs show
SHOW = "2026-12-18T19:00:00+01:00"
H19 = H("h19", SHOW, "2026-12-18T21:30:00+01:00")
e, m = one("doors copy names doors and show", H19,
           K("k1730", "2026-12-18T17:30:00+01:00",
             desc="Dørene åpner 17.30, konserten starter 19.00."), rule="doors_vs_show")
assert e["start"] == SHOW and e["end"] == H19["end"], e
assert m[0]["time_conflict"] == {"start": [SHOW, "2026-12-18T17:30:00+01:00"]}, m
for desc in ("Dørene åpner kl. 17:30.", "Doors open 5.30 pm", "Einlass 17:30",
             "Døråpning: 17.35"):
    one(f"show copy states the doors time ({desc})", dict(H19, description=desc),
        K("k1730", "2026-12-18T17:30:00+01:00"), rule="doors_vs_show")
apart("doors copy states only its own time", H19,
      K("k1730", "2026-12-18T17:30:00+01:00", desc="Doors open 17:30."))
apart("doors phrase without a time", dict(H19, description="Dørene åpner en time før."),
      K("k1730", "2026-12-18T17:30:00+01:00"))
apart("doors time does not match", dict(H19, description="Dørene åpner 18.00."),
      K("k1730", "2026-12-18T17:30:00+01:00"))
apart("Ingen innslipp etter ...",
      dict(H19, description="Ingen innslipp etter at forestillingen har startet."),
      K("k1730", "2026-12-18T17:30:00+01:00",
        desc="Ingen innslipp etter at forestillingen har startet."))
MJ = dict(title="Juleshow med Mjøsgutta", venue="Hamar kulturhus")
apart("QA: second showing 20:30, doors text 18.30 on the 19:00 copy",
      H("mh19", "2026-12-19T19:00:00+01:00", desc="Dørene åpner 18.30.", **MJ),
      K("mk2030", "2026-12-19T20:30:00+01:00", **MJ))
apart("QA: the same with the sources swapped",
      K("mk19", "2026-12-19T19:00:00+01:00", desc="Dørene åpner 18.30.", **MJ),
      H("mh2030", "2026-12-19T20:30:00+01:00", **MJ))
apart("second showing 90 min later, no doors text",
      H("mh19", "2026-12-19T19:00:00+01:00", **MJ), K("mk2030", "2026-12-19T20:30:00+01:00", **MJ))
D = "Dørene åpner 17.30."
apart("91 min", dict(H19, description="Dørene åpner 17.29."),
      K("k1729", "2026-12-18T17:29:00+01:00"))
apart("one source", dict(H19, description=D), H("h1730", "2026-12-18T17:30:00+01:00"))
apart("venue missing", dict(H19, description=D), K("k1730", "2026-12-18T17:30:00+01:00", venue=""))
apart("other venue", dict(H19, description=D),
      K("k1730", "2026-12-18T17:30:00+01:00", venue="Elverum kirke"))
apart("looser title only", dict(H19, description=D),
      K("k1730", "2026-12-18T17:30:00+01:00",
        title="Mjøsbandet: vinterkonsert og julestemning i storsalen"))
apart("other day", dict(H19, description=D), K("k1730", "2026-12-19T17:30:00+01:00"))

# QA's orderings: every copy has an exact twin; the doors pass must not pair across.
h19 = H("q_h19", "2026-12-19T19:00:00+01:00", desc="Dørene åpner 18.30.", **MJ)
h2030 = H("q_h2030", "2026-12-19T20:30:00+01:00", desc="Dørene åpner 19.00.", **MJ)
k2030 = K("q_k2030", "2026-12-19T20:30:00+01:00", **MJ)
k19 = K("q_k19", "2026-12-19T19:00:00+01:00", **MJ)
for order in ([h19, h2030, k2030, k19], [k19, k2030, h2030, h19]):
    kept, merged = run(*order)
    pairs = sorted(sorted((x["kept"], x["dropped"])) for x in merged)
    assert len(kept) == 2 and pairs == sorted([sorted((h19["source_url"], k19["source_url"])),
                                               sorted((h2030["source_url"], k2030["source_url"]))]), \
        f"order {[x['source_url'] for x in order]}: {pairs}"
    assert {x["rule"] for x in merged} == {"base"}, merged
    n += 1
# A copy already matched by base is never taken by the doors pass.
kept, merged = run(H19, K("k19", SHOW),
                   K("k1730", "2026-12-18T17:30:00+01:00",
                     desc="Dørene åpner 17.30, konserten starter 19.00."))
assert len(kept) == 2 and [x["rule"] for x in merged] == ["base"], merged
n += 1

# Kept copy (Hamar) is the doors listing: the show time is published.
e, m = one("kept copy at the doors time",
           H("hd", "2026-12-18T17:30:00+01:00", desc="Dørene åpner 17.30, showet starter 19.00."),
           K("ks", SHOW, "2026-12-18T21:00:00+01:00"), rule="doors_vs_show")
assert e["source_url"].endswith("/hd") and e["start"] == SHOW, e
assert e["end"] == "2026-12-18T21:00:00+01:00", e
assert m[0]["time_conflict"] == {"start": [SHOW, "2026-12-18T17:30:00+01:00"]}, m
assert m[0].get("time_taken_from_dropped"), m

# 2. published start/end
ADV = dict(title="Adventskonsert med Hamar kammerkor", venue="Hamar domkirke")
h18 = H("h18", "2026-12-10T18:00:00+01:00", **ADV)
k1819 = K("k1819", "2026-12-10T18:00:00+01:00", "2026-12-10T19:00:00+01:00", **ADV)
e, m = one("lecturer: kept 18:00, dropped 18:00-19:00", h18, k1819)
assert e["start"] == h18["start"] and e["end"] == k1819["end"], e
assert m[0].get("end_taken_from_dropped") and "time_conflict" not in m[0], m
h1819 = dict(k1819, source_id="hamar_kommune", source_url=h18["source_url"])
k18 = dict(h18, source_id="kulturradar", source_url=k1819["source_url"])
e, m = one("lecturer reversed: kept 18:00-19:00, dropped 18:00", h1819, k18)
assert e["end"] == h1819["end"] and "time_conflict" not in m[0], (e, m)

LYS = dict(title="Lysfest i Strandgateparken", venue="Strandgateparken")
timed = H("t", "2026-12-13T16:00:00+01:00", **LYS)
day = K("d", "2026-12-13T00:00:00+01:00", "2026-12-13T23:59:59+01:00", **LYS)
e, m = one("date-only same-day end is no end", timed, day)
assert e["start"] == timed["start"] and e["end"] is None and "time_conflict" not in m[0], (e, m)
multi = dict(day, end="2026-12-15T23:59:59+01:00")
e, _ = one("date-only multi-day end is an end", timed, multi)
assert e["end"] == multi["end"], e
e, m = one("date-only multi-day kept copy: timed start, own multi-day end",
           dict(multi, source_id="hamar_kommune"), dict(timed, source_id="kulturradar"))
assert e["start"] == timed["start"] and e["end"] == multi["end"] and e["time_known"], e
assert m[0].get("time_taken_from_dropped") and "time_conflict" not in m[0], m
e, m = one("QA: never shorten a multi-day span: date-only 13-15 Dec kept, timed 16:00-18:00",
           dict(multi, source_id="hamar_kommune"),
           dict(timed, source_id="kulturradar", end="2026-12-13T18:00:00+01:00"))
assert e["start"] == timed["start"] and e["end"] == multi["end"], e
assert m[0]["time_conflict"] == {"end": [multi["end"], "2026-12-13T18:00:00+01:00"]}, m
MES = dict(title="Julemesse på Hamar", venue="Hamar Olympiahall")
e, m = one("never shorten a multi-day span: one day kept, three days dropped",
           H("m1", "2026-12-11T10:00:00+01:00", "2026-12-11T16:00:00+01:00", **MES),
           K("m3", "2026-12-11T10:00:00+01:00", "2026-12-13T16:00:00+01:00", **MES))
assert e["end"] == "2026-12-13T16:00:00+01:00" and m[0].get("end_taken_from_dropped"), (e, m)
assert m[0]["time_conflict"] == {"end": ["2026-12-13T16:00:00+01:00",
                                         "2026-12-11T16:00:00+01:00"]}, m

e, m = one("QA: an end before the published start is no end",
           dict(day, source_id="hamar_kommune", source_url="https://synthetic.invalid/check/dh"),
           K("k19e18", "2026-12-13T19:00:00+01:00", "2026-12-13T18:00:00+01:00", **LYS))
assert e["start"] == "2026-12-13T19:00:00+01:00" and e["end"] is None, e

zero = H("z", "2026-12-06T14:30:00+01:00", "2026-12-06T14:30:00+01:00", title="Barnas jul",
         venue="Prøysenhuset")
e, _ = one("end equal to start counts as none", zero,
           dict(zero, source_id="kulturradar", source_url="https://synthetic.invalid/check/z2",
                end="2026-12-06T16:00:00+01:00"))
assert e["end"] == "2026-12-06T16:00:00+01:00", e

e, m = one("different same-day ends", H("a", "2026-12-12T17:00:00+01:00", "2026-12-12T18:00:00+01:00"),
           K("b", "2026-12-12T17:00:00+01:00", "2026-12-12T18:30:00+01:00"))
assert e["end"] == "2026-12-12T18:00:00+01:00", e
assert m[0]["time_conflict"] == {"end": ["2026-12-12T18:00:00+01:00",
                                         "2026-12-12T18:30:00+01:00"]}, m
e, m = one("same instant, other spelling", H("a", "2026-12-17T19:00:00+01:00"),
           K("b", "2026-12-17T18:00:00Z"))
assert "time_conflict" not in m[0], m

# 3. controls
apart("3 h apart the same day", h18, K("k21", "2026-12-10T21:00:00+01:00", **ADV))
apart("consecutive days", h18, K("k11", "2026-12-11T18:00:00+01:00", **ADV))

print(f"{n} duplicate-time cases as expected")
print("PASS")
