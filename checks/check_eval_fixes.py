"""Regression check for the four defects the evaluation harness found (exam 3.1).
Exit 0 = PASS, exit 1 = FAIL. Offline, mock LLM, deterministic. Writes only a
temporary database in the system temp folder (deleted afterwards), never
out/events.db.

1. Naive / date-only times (fix 1): sources.base.normalise_iso gives Oslo
   offsets by the EU summer-time rule; is_past, enrich() and server.listing
   never raise on naive or unparsable values; server.load_events on a
   database with such events returns the list instead of failing.
2. PII (fix 2): every MUST_REDACT string loses its number, every MUST_KEEP
   string is unchanged, and the spaces around a number are kept.
3. Municipality (fix 3): the hand-checked Hamar kommune items get their
   kommune, Kulturradar towns map to kommuner; the per-rule counts and every
   item whose value changes (old rule: source town, else Hamar) are printed.
4. Cancellation (fix 4): STRONG phrases count, BENIGN ticket terms do not;
   on the real fixtures the items newly cancelled by the description are
   printed (0 on the committed fixtures; a new one needs a hand check).
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from harness import db  # noqa: E402
from harness.budget import Budget  # noqa: E402
from harness.llm import make_client  # noqa: E402
from harness.models import RawItem  # noqa: E402
from harness.pii import redact  # noqa: E402
from harness.places import resolve, venue_hint  # noqa: E402
from harness.sources.base import normalise_dates, normalise_iso  # noqa: E402
from harness.stages import pipeline  # noqa: E402
from harness.stages.enrich import CANCELLED, cancelled_in_text, enrich, is_past  # noqa: E402
from harness.web import server  # noqa: E402

NOW = datetime.fromisoformat("2026-11-30T12:00:00+01:00")


def item(**kw) -> RawItem:
    base = dict(source_id="hamar_kommune", url="https://synthetic.invalid/fix/x",
                fetched_at="2026-11-30T10:00:00+00:00", title="Test", start="", venue="")
    return RawItem(**{**base, **kw})


# 1. dates -------------------------------------------------------------------------------
for raw, end, want in [
    ("2026-12-27T17:00:00", False, "2026-12-27T17:00:00+01:00"),     # winter: CET
    ("2026-07-01T17:00:00", False, "2026-07-01T17:00:00+02:00"),     # summer: CEST
    ("2026-03-29T01:30:00", False, "2026-03-29T01:30:00+01:00"),     # before the switch
    ("2026-03-29T03:30:00", False, "2026-03-29T03:30:00+02:00"),     # after the switch
    ("2026-10-25T03:30:00", False, "2026-10-25T03:30:00+01:00"),     # back to CET
    ("2026-12-20", False, "2026-12-20T00:00:00+01:00"),              # date only: start
    ("2026-12-20", True, "2026-12-20T23:59:59+01:00"),               # date only: end
    ("2026-12-04T18:00:00+01:00", False, "2026-12-04T18:00:00+01:00"),  # source offset kept
    ("2026-11-30T11:30:00Z", False, "2026-11-30T11:30:00Z"),
    ("neste fredag", False, "neste fredag"), ("", False, ""), (None, True, None),
]:
    got = normalise_iso(raw, end_of_day=end)
    assert got == want, f"normalise_iso({raw!r}) = {got!r}, want {want!r}"

for start, end in [("2026-12-27T17:00:00", None), ("2026-12-27", "2026-12-27"),
                   ("2026-12-27T17:00:00+01:00", "kl 19"), ("x", "y"),
                   ("2026-12-27T17:00:00+01:00", "2026-12-27T19:00:00")]:
    is_past(item(start=start, end=end), NOW)        # must not raise
assert not is_past(item(start="2026-12-27T17:00:00"), NOW)
assert is_past(item(start="2026-11-30T11:00:00"), NOW)  # 11:00 Oslo, naive: past

raw_items = [item(url=f"https://synthetic.invalid/fix/{i}", title=f"Robust {i}", start=s, end=e)
             for i, (s, e) in enumerate([("2026-12-27T17:00:00", None), ("2026-12-27", None),
                                         ("snart", None), ("2026-12-27T17:00:00+01:00", "x")])]
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    events, _ = enrich(raw_items, make_client("mock", mock=True), "mock", 0.2,
                       Budget(max_turns=10, max_tokens=10000, max_seconds=60), now=NOW)
assert len(events) == 4, "enrich lost or crashed on naive/odd dates (no normalisation)"

for e in [{"start": "2026-12-27T17:00:00"}, {"start": "x"}, {"start": None}, {},
          {"start": "2026-12-27T17:00:00+01:00", "end": "kl 19"},
          {"start": "2026-12-27T17:00:00+01:00", "end": "2026-12-27T19:00:00"}]:
    server.listing(e, NOW)                           # must not raise
assert server.listing({"start": "2026-12-27T17:00:00"}, NOW) is not None
assert server.listing({"start": "x"}, NOW) is None

tmp = Path(tempfile.mkdtemp(prefix="check_eval_fixes_"))
old_path = db.DB_PATH
try:
    db.DB_PATH = tmp / "events.db"
    conn = db.connect()
    rows = [{"title": t, "start": s, "end": None, "venue": "V", "source_id": "hamar_kommune",
             "source_url": f"https://synthetic.invalid/fix/db{i}", "language": "no",
             "category": "other", "municipality": "Hamar", "cancelled": False,
             "summary_en": "x", "summary_no": "x", "summary_de": "x", "description": ""}
            for i, (t, s) in enumerate([("good", "2099-01-01T18:00:00+01:00"),
                                        ("naive", "2099-01-02T18:00:00"),
                                        ("garbage", "snart"), ("date only", "2099-01-03")])]
    with contextlib.redirect_stderr(io.StringIO()):
        with db.write_transaction(conn):
            pipeline.store_enriched(conn, rows, {"check": True})
        with db.write_transaction(conn):
            pipeline.rebuild(conn, [], {}, stage="match")
    conn.close()
    listed = {e["title"] for e in server.load_events()}
finally:
    db.DB_PATH = old_path
    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()
assert listed == {"good", "naive", "date only"}, f"load_events listed {listed}"

# 2. PII ---------------------------------------------------------------------------------
# Test numbers start with 0: they match the patterns but are not Norwegian numbers.
MUST_REDACT = ["01234567", "012 34 567", "01 23 45 67", "012-34-567", "+47 01 23 45 67",
               "+4701234567", "004701234567", "0047 012 34 567", "tlf.01234567",
               "tlf+4701234567", "Tlf+47 01 23 45 67", "tlf004701234567",   # glued to a word
               "01.23.45.67", "012.34.567",                                  # dotted
               "47 01 23 45 67", "Tlf. 4701234567", "47-01-23-45-67",        # bare 47 prefix
               "post@example.com", "fornavn.etternavn@kommune.invalid"]
MUST_KEEP = ["Sesong 2026-2027", "Sesong 2026–2027", "2025 2026 2027", "kl 1800-2000",
             "kl 1800–2000", "(2025-2026)", "år 1999-2000", "2026-12-04", "2026-12-04T18:00",
             "Pris 350 kr", "18.30-20.00", "1. desember", "12345678901", "Åpent 10-16",
             "2026-12-04 2026-12-05", "04.12.2026", "kl. 10.00-12.00", "1.234.567 kr",
             "47 deltakere", "kl 19 47", "47 år", "Rom 47, 2. etg"]
# Documented over-matches (fail safe: redacted although harmless), pinned so a change shows:
for s_ in ["10 11 12 13 desember", "Uke 48 49 50 51", "10-12 13-15"]:
    assert "[telefon fjernet]" in redact(s_), f"documented over-match changed: {s_!r}"
for s in MUST_REDACT:
    r = redact(s)
    assert "fjernet]" in r and not re.search(r"\d{2}|@", r), f"not redacted: {s!r} -> {r!r}"
for s in MUST_KEEP:
    assert redact(s) == s, f"redacted although not a phone/email: {s!r} -> {redact(s)!r}"
for s, want in [("tlf 012 34 567 eller", "tlf [telefon fjernet] eller"),
                ("Ring 012-34-567.", "Ring [telefon fjernet]."),
                ("tlf: 01 23 45 67, epost: a@b.invalid", "tlf: [telefon fjernet], epost: [epost fjernet]"),
                ("Tlf+47 01 23 45 67 eller", "Tlf[telefon fjernet] eller")]:
    assert redact(s) == want, f"spaces not kept: {s!r} -> {redact(s)!r}"
damaged = [x["url"] for f in ("hamar_kommune", "kulturradar")
           if (ROOT / "fixtures" / f"{f}.json").is_file()
           for x in json.loads((ROOT / "fixtures" / f"{f}.json").read_text(encoding="utf-8"))
           if "[telefon fjernet]" in x["title"]]

# 3. municipality ------------------------------------------------------------------------
HAND_CHECKED = {   # url tail -> kommune (from the address / venue, checked by hand)
    "apent-skaperverksted-32": "Ringsaker", "handarbeidstreff-30": "Ringsaker",
    "strikketreff-pa-biblioteket-6": "Løten", "barnas-jul-med-forestilling-kl1430-1": "Ringsaker",
    "juleapning-hos-fru-g-22": "Ringsaker", "tur-med-hest-og-vogn-44": "Ringsaker",
    "julefestivalen-i-proysenland": "Ringsaker", "moelvpotten-2026-9": "Ringsaker",
    "frivilligbors-i-loten": "Løten", "julemesse": "Løten",
    "aker-kunst-og-handverk-9": "Hamar", "guttejente": "Hamar",
    "juleteatret-2026-en-julefortelling-av-charles-dickens": "Hamar",
}
changes, rules, conflicts, unmapped = [], Counter(), [], Counter()
for name in ("hamar_kommune", "kulturradar"):
    fx = ROOT / "fixtures" / f"{name}.json"
    if not fx.is_file():
        continue
    for x in json.loads(fx.read_text(encoding="utf-8")):
        it = normalise_dates(RawItem(**x))
        new, rule = resolve(it)
        rules[(name, rule)] += 1
        old = it.municipality or ("Hamar" if name == "hamar_kommune" else "")
        if new != old:
            changes.append((name, old, new, rule, it.venue, it.url.rsplit("/", 1)[1]))
        if rule == "unmapped":
            unmapped[new] += 1
        hint = venue_hint(it)
        if rule == "postcode" and hint and hint != new:
            conflicts.append((it.venue, it.address, new, hint))
        tail = it.url.rsplit("/", 1)[1]
        if name == "hamar_kommune" and tail in HAND_CHECKED:
            assert new == HAND_CHECKED[tail], f"{tail}: {new!r}, hand check says {HAND_CHECKED[tail]!r}"
assert resolve(item(source_id="kulturradar", municipality="Moelv"))[0] == "Ringsaker"
assert resolve(item(source_id="kulturradar", municipality="Otta"))[0] == "Sel"
assert resolve(item(venue="Hamar kulturhus"))[0] == "Hamar"
assert resolve(item(venue="Et sted"))[1] == "default"
assert resolve(item(source_id="kulturradar", venue="Stange Kirke og Hamar Domkirke"))[1] == "none"
# /api/config "towns": lowercase keys, values exactly as resolve() stores them
from harness.places import towns  # noqa: E402
T = towns()
assert T and all(k == k.casefold() for k in T), "towns keys must be lowercase"
assert T["moelv"] == "Ringsaker" and T["otta"] == "Sel"
assert all(resolve(item(source_id="kulturradar", municipality=k))[0] == v for k, v in T.items())
assert all(v.casefold() in T for v in T.values()), "every kommune value must also be a key"
assert T["sel"] == "Sel" and T["nord-aurdal"] == "Nord-Aurdal"
# a broken municipalities.yaml must not take down /api/config
import yaml as _yaml  # noqa: E402
_web = _yaml.safe_load((ROOT / "config" / "web.yaml").read_text(encoding="utf-8"))
_real = server.towns
server.towns = lambda: (_ for _ in ()).throw(_yaml.YAMLError("broken"))
try:
    with contextlib.redirect_stderr(io.StringIO()):
        assert server.App(_web).towns == {}
finally:
    server.towns = _real
assert server.App(_web).towns == T
# match: a "default" municipality gives way to a merged copy's real one
from harness.stages.match import match  # noqa: E402
_base = {"title": "Julekonsert i kirka", "start": "2026-12-12T18:00:00+01:00", "venue": "Kirka",
         "category": "concert", "summary_en": "x", "summary_no": "x", "summary_de": "x"}
_kept, _ = match([dict(_base, source_id="hamar_kommune", source_url="https://synthetic.invalid/a",
                       municipality="Hamar", municipality_rule="default"),
                  dict(_base, source_id="kulturradar", source_url="https://synthetic.invalid/b",
                       municipality="Ringsaker", municipality_rule="source_town")],
                 ["hamar_kommune", "kulturradar"])
assert len(_kept) == 1 and _kept[0]["source_id"] == "hamar_kommune" \
    and _kept[0]["municipality"] == "Ringsaker", _kept
_kept, _ = match([dict(_base, source_id="hamar_kommune", source_url="https://synthetic.invalid/a",
                       municipality="Hamar", municipality_rule="default"),
                  dict(_base, source_id="kulturradar", source_url="https://synthetic.invalid/b",
                       municipality="Hadeland", municipality_rule="unmapped")],
                 ["hamar_kommune", "kulturradar"])
assert len(_kept) == 1 and _kept[0]["municipality"] == "Hamar", "an unmapped region replaced a default"
# trips: a timed start with a date-only end (23:59:59) -> end unknown, 2-hour guess


class _FakeEntur:
    def trips(self, a, b, when, n, arrive_by=True, rejected=None, deadline=None):
        self.when = when
        return []


_app = server.App.__new__(server.App)
_app.cfg = {"entur": {"enabled": True, "trips": 3, "arrive_minutes_before": 15,
                      "return_minutes_after": 10}}
_app.entur = _FakeEntur()
_app.venue_place = lambda e: {"name": "Kirka", "lat": 60.79, "lon": 11.07}
for _end, _guessed, _depart in [("2026-12-27T23:59:59+01:00", True, "2026-12-27T19:10:00+01:00"),
                                ("2026-12-27T23:59:00+01:00", True, "2026-12-27T19:10:00+01:00"),
                                ("2026-12-27T21:00:00+01:00", False, "2026-12-27T21:10:00+01:00")]:
    _app.event = lambda eid, _end=_end: {"start": "2026-12-27T17:00:00+01:00", "end": _end,
                                         "time_known": True}
    _r = _app.trips("x", {"lat": 60.8, "lon": 11.0}, "return")
    assert (_r["time_guessed"], _r["depart_after"]) == (_guessed, _depart), (_end, _r)

# 4. cancellation ------------------------------------------------------------------------
STRONG = ["Årets julemarked er dessverre avlyst på grunn av været.", "Konserten er avlyst.",
          "Forestillingen må dessverre avlyses.", "Konserten avlyses.", "AVLYST\nNy dato kommer.",
          "The concert has been cancelled.", "This event is cancelled.", "Turen ble avlyst.",
          "Avlyst!", "Avlyst på grunn av sykdom.", "CANCELLED\nSorry for the trouble.",
          "Konserten 12. desember er avlyst. Ny dato kommer.",    # ordinal dot, real end
          "Konserten ble dessverre avlyst."]                       # past tense, no history signal
BENIGN = ["Ved avlysning refunderes billetten.", "Dersom arrangementet avlyses, får du beskjed.",
          "Konserten er ikke avlyst.", "Arrangementet avlyses ikke selv om det regner.",
          "Cancellation policy: tickets are refunded if the event is cancelled.",
          "Om konserten blir avlyst, sier vi fra.", "Kampen avlyses ved dårlig is.",
          "Avlyst-festen er tilbake!", "Refund if the show is cancelled by the venue.",
          "I tilfelle konserten blir avlyst, refunderes billetten.",
          # condition after the statement, earlier/other event, negation anywhere (QA round 2)
          "Konserten blir avlyst om det regner.", "The event is cancelled if it rains.",
          "Konserten er avlyst om været er dårlig.", "Konserten som ble avlyst i vår, kommer nå.",
          "Forrige konsert ble avlyst, nå prøver vi igjen!",
          "Det er ikke sånn at kvelden er avlyst.",
          # condition before a date with dots (QA round 3: no sentence split there)
          "Dersom konserten 12. desember blir avlyst, får du pengene tilbake.",
          "Hvis kampen lør. 5. des. blir avlyst, refunderes billetten.",
          "If the show on Dec. 5 is cancelled, you get a refund.",
          # past cancellations (history, not news)
          "Konserten ble avlyst i 2020 pga. korona, nå er den tilbake.",
          "Arrangementet ble avlyst under pandemien, men er nå tilbake.",
          "Konserten i 2021 ble avlyst."]
# with the event's own year, an earlier year is history and the same year is news
assert not cancelled_in_text("Konserten i 2021 ble avlyst.", 2026)
assert cancelled_in_text("Konserten 12. desember 2026 ble avlyst.", 2026)
for s in STRONG:
    assert cancelled_in_text(s), f"strong cancellation missed: {s!r}"
for s in BENIGN:
    assert not cancelled_in_text(s), f"ticket term read as a cancellation: {s!r}"
newly, by_title = [], 0
for name in ("hamar_kommune", "kulturradar"):
    fx = ROOT / "fixtures" / f"{name}.json"
    if fx.is_file():
        for x in json.loads(fx.read_text(encoding="utf-8")):
            if CANCELLED.search(x["title"]):
                by_title += 1
            elif cancelled_in_text(x["description"]):
                newly.append((name, x["url"], x["title"]))

print(f"dates: naive/date-only/garbage handled by normalise_iso, is_past, enrich, listing, "
      f"load_events (listed {sorted(listed)})")
print(f"pii: {len(MUST_REDACT)} redacted, {len(MUST_KEEP)} kept; fixture titles still damaged "
      f"by the old rule (fixed at the next live probe): {len(damaged)} {damaged}")
print("municipality rules: " + ", ".join(f"{n}/{r} {c}" for (n, r), c in sorted(rules.items())))
print(f"municipality changes vs the old rule: {len(changes)} "
      f"(hamar_kommune {sum(c[0] == 'hamar_kommune' for c in changes)}, "
      f"kulturradar {sum(c[0] == 'kulturradar' for c in changes)})")
for c in sorted(set((n, o, nw, r) for n, o, nw, r, *_ in changes)):
    n_items = sum(1 for x in changes if x[:4] == c)
    print(f"  {c[0]}: {c[1]!r} -> {c[2]!r} ({c[3]}) x{n_items}")
for c in changes:
    if c[0] == "hamar_kommune":
        print(f"    {c[5]}: {c[4]!r} {c[1]} -> {c[2]}")
print(f"unmapped source towns kept as given: {dict(unmapped)}")
for v, a, k, h in conflicts:
    print(f"postcode vs venue disagree (postcode wins, check by hand): {v!r} at {a!r}: {k} vs {h}")
print(f"cancellation: {len(STRONG)} strong phrases caught, {len(BENIGN)} ticket terms ignored; "
      f"real fixtures: {by_title} cancelled by title, {len(newly)} newly by description {newly}")
print("PASS")
