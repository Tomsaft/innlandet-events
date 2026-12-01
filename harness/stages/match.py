"""Fuzzy matching: find the same event listed twice in slightly different ways.

Runs after dedupe. dedupe.py only merges exact keys (normalised title + UTC
start + venue); as more sources come in, the same event shows up as
"KONSERT: Hagen Vinter" at "Kulturhuset Hamar" in one place and "Hagen Vinter"
at "Kulturhuset" in another. This stage catches those.

Pure code, no LLM: no model call, so Budget does not apply. Stdlib only.

Two events are the same when they are on the same Oslo calendar day and one
of four rules fires (checked in this order; the report names the one),
or the doors_vs_show fallback pass pairs them:

  url_identity  A normalised link of one (source_url or original_url) equals
                a normalised link of the other, and the starts are at most
                CROSS_MAX_MINUTES apart (or a time is unknown). Titles may
                differ. A link that two events of the same source share on the
                same day (a series ticket page, a venue's programme page) is
                ambiguous and never counts; neither does a bare home page.
                The titles must share a significant token (or pass a title
                rule), except for a Ticketmaster /event/<id> link.
  base          (any two events, also from the same source) all three hold:
    (a) time:  starts at most MAX_MINUTES apart; an unknown time on either
               side means the same day is enough.
    (b) title: token-set Jaccard >= TITLE_JACCARD, or difflib ratio >=
               TITLE_RATIO, or one normalised title contains the other as a
               whole-word phrase and the shorter has >= CONTAIN_MIN_TOKENS tokens.
    (c) venue: see venue_rule() below.
  same_source_exact  (same source) starts EXACTLY equal (both times known),
                equal non-empty venue keys, and the shorter title's
                significant tokens are a subset of the longer's (an
                aggregator importing one show twice: "Lørdagsbarn" vs
                "Lørdagsbarn: Jul med Prøysen").
  cross_source  (only events from DIFFERENT sources) all three hold:
    (a) starts at most CROSS_MAX_MINUTES apart, or a time unknown;
    (b) title, without stop words: containment (shared tokens / tokens of the
        shorter title) >= CROSS_CONTAIN, or Jaccard >= CROSS_JACCARD; either
        way with >= 2 shared significant tokens (4+ chars, not a generic
        event word such as "julekonsert" or "bingo"), or the shorter title's
        significant tokens all in the longer title;
    (c) venue compatible (venue_rule). The same-municipality fallback only
        counts here when the base title rule holds and both known starts are
        at most MAX_MINUTES apart ("Teater Innlandet scene" vs "Hamar
        Kulturhus" for the same show at the same time). A missing venue
        together with an unknown time never passes.
  doors_vs_show  NOT in compare(): a fallback pass in match() after the
                clustering, between events still alone that match no other
                event of the day, and only for a pair that is each other's
                only candidate (doors_match): one source lists the doors
                time, the other the show, at most DOORS_MAX_MINUTES apart,
                and a doors time stated in a text equals the earlier start.

Venue rule: one side missing; or folded venues similar (ratio >= VENUE_RATIO)
or one contains the other as whole words; or the same after venue keys
(aliases from config, then town names, "kulturhus", "scene", "salen" ... and
punctuation stripped); or (base rule only) same municipality and title ratio
>= SAME_TOWN_TITLE_RATIO.

The kept copy is the one from the higher-priority source (list passed in,
else input order). Empty fields of the kept copy are filled from the dropped
one; nothing it already has is overwritten. Start and end are decided
together (_resolve_time): the most specific consistent information wins (a
timed start over a date-only one, the show time over the doors time, a
known end over none, a multi-day span never shortened), otherwise the kept copy's, and
where known values disagree the merge entry gets `time_conflict`
{"start"/"end": [published, other]}. Every output event gets
`also_listed_at`: all source URLs of its cluster, its own first. The report
lists every merge with the rule that fired, and `near_misses`: pairs from
different sources on the same day that were kept apart although a title score
was within NEAR_MISS_MARGIN below its threshold, or the titles matched but
time, venue or complete linkage kept them apart, so thresholds can be tuned.
"""
import difflib
import re
import unicodedata
from datetime import date, datetime, time as dtime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit

from harness.stages.overrides import Overrides

MAX_MINUTES = 30
TITLE_JACCARD = 0.6
TITLE_RATIO = 0.85
CONTAIN_MIN_TOKENS = 2
VENUE_RATIO = 0.8
SAME_TOWN_TITLE_RATIO = 0.95
# Cross-source only (two different sources): looser, since copies are reworded.
CROSS_MAX_MINUTES = 60
CROSS_CONTAIN = 0.5
CROSS_JACCARD = 0.45
SIGNIFICANT_MIN_LEN = 4
NEAR_MISS_MARGIN = 0.15
# doors_vs_show (fallback pass): a listing at the doors time and one at the show time.
DOORS_MAX_MINUTES = 90
DOORS_TOLERANCE = 5            # minutes between the stated doors time and the other start
# A doors phrase and the time stated right after it (casefolded text). Only
# with a time: "Dørene åpner 18.30", "dørene åpner kl. 18:30", "Døråpning:
# 18.30", "doors open 6.30 pm", "Doors: 18:30", "Einlass 18:30". ("innslipp"
# is not a doors word: "Ingen innslipp etter at forestillingen har startet".)
_TIME = (r"(?P<kl>kl\.?\s*)?(?P<h>\d{1,2})(?:[.:](?P<m>\d{2}))?"
         r"(?:\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?!\w))?")
# A Norwegian date right after the phrase is skipped, not read as a time:
# "Dørene åpner 19.12. kl 18.00" is 18:00 ("dd.mm." with its dot, or a
# "dd.mm" / "dd/mm" followed by "kl"). Without "kl" or a dot, "19.12" is 19:12.
# Only a real day and month (1-31, 1-12): "Dørene åpner 18.30. 19.30: konsertstart"
# is doors 18:30 (30 is no month), not a skipped date before 19:30.
_DAY, _MONTH = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0?[1-9]|1[0-2])"
_DATE_SKIP = (r"(?:" + _DAY + r"\." + _MONTH + r"\.(?:\d{2,4})?\s*"
              r"|" + _DAY + r"[./]" + _MONTH + r"\s*(?=kl\b))?")
_DOORS_RE = re.compile(
    r"(?:\bd[øo]r(?:ene|a|er)?\s+[åa]pne[rs]?|\bd[øo]r[åa]pning|\bdoors?(?:\s+opens?)?"
    r"|\beinlass)\b\s*[:\-–]?\s*(?:fra\s+|from\s+|at\s+|ab\s+|um\s+)?" + _DATE_SKIP
    + _TIME)
_CLOCK_RE = re.compile(r"(?<![\d.:])(?:kl\.?\s*)?(\d{1,2})[.:](\d{2})(?![\d.:]\d)")


def _minute_of(m: re.Match) -> int | None:
    """Minutes after midnight of a _TIME match, or None (an hour alone only
    counts with 'kl' or am/pm)."""
    h, mi, ap = int(m["h"]), int(m["m"] or 0), (m["ap"] or "").replace(".", "")
    if not (m["m"] or m["kl"] or ap) or mi > 59:
        return None
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    return h * 60 + mi if h <= 23 else None


def doors_times(text: str | None) -> list[int]:
    """Doors times stated in a text, as minutes after midnight."""
    found = (_minute_of(m) for m in _DOORS_RE.finditer((text or "").casefold()))
    return [t for t in found if t is not None]


def clock_times(text: str | None) -> list[int]:
    """Every hh.mm / hh:mm time in a text, as minutes after midnight."""
    return [int(h) * 60 + int(m) for h, m in _CLOCK_RE.findall((text or "").casefold())
            if int(h) <= 23 and int(m) <= 59]

# Filled into the kept copy only when it has no value of its own. The end is
# not here: it is decided with the start (_resolve_time).
MERGE_FIELDS = ["venue", "summary_en", "summary_no", "summary_de", "municipality",
                "original_url"]

FILLER = ["velkommen til", "avlyst", "utsatt", "konsert", "cancelled"]
_FILLER_RE = re.compile(r"\b(?:" + "|".join(re.escape(f) for f in FILLER) + r")\b")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_PUNCT_RE = re.compile(r"[^\w\s]|_")
_NORDIC = str.maketrans({"æ": "ae", "ø": "o", "å": "a"})

# Folded forms. Stop words never count for cross-source title scores; generic
# event words count for the scores but are never the "significant" shared token.
STOPWORDS = {"og", "i", "pa", "med", "av", "til", "for", "fra", "om", "en", "et", "ei",
             "den", "det", "de", "som", "ved", "hos", "the", "and", "of", "a", "an",
             "in", "at", "on", "with", "by", "to", "live", "x"}
GENERIC = {"julekonsert", "konsert", "konserter", "konserten", "jul", "julen", "teater",
           "teateret", "forestilling", "show", "juleshow", "utstilling", "bingo",
           "musikkbingo", "quiz", "kurs", "workshop", "verksted", "juleverksted", "marked",
           "julemarked", "festival", "kveld", "aften", "dag", "dager", "helg", "helgen",
           "barn", "familie", "familiens", "tur", "trening", "foredrag", "omvisning",
           "kafe", "middag", "fest", "julebord", "gudstjeneste", "messe", "film",
           "kino", "stand", "comedy", "event", "hamar", "lillehammer", "gjovik",
           "innlandet", "barnas", "riksteatret", "teaterforestilling", "konsertserie",
           "jazz", "blues", "rock", "quiz", "julemoro", "matine"}
# Stripped from venue keys (whole words, folded).
VENUE_WORDS = {"kulturhus", "kulturhuset", "scene", "scenen", "salen", "storsalen"}
TOWNS = {"hamar", "lillehammer", "gjovik", "elverum", "kongsvinger", "brumunddal",
         "moelv", "stange", "loten", "ringsaker", "raufoss", "otta", "fagernes", "tynset",
         "trysil", "lena", "dokka", "vinstra", "gran", "jessheim", "innlandet"}
_TM_HOST_RE = re.compile(r"(?:^|\.)(ticketmaster\.[a-z.]+)$")
_TM_EVENT_RE = re.compile(r"^/(?:[^/]+/)*event/(?:[^/]+/)*([0-9A-Za-z]+)$")


def _fold(s: str | None) -> str:
    """casefold, æ/ø/å -> ae/o/a, strip accents, drop punctuation, collapse spaces."""
    s = (s or "").casefold().translate(_NORDIC)
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return " ".join(_PUNCT_RE.sub(" ", s).split())


def norm_title(s: str | None) -> str:
    """For comparison only: folded, without years and filler words."""
    folded = _fold(s)
    stripped = " ".join(_FILLER_RE.sub(" ", _YEAR_RE.sub(" ", folded)).split())
    return stripped or folded  # a title that is only filler stays comparable


def norm_venue(s: str | None) -> str:
    return _fold(s)


def venue_key(s: str | None, aliases: dict[str, str] | None = None,
              towns: set[str] | None = None) -> str:
    """Venue for comparison: alias applied, town names and words like
    'kulturhus', 'scene', 'salen' removed. Falls back to the folded name if
    nothing is left (e.g. "Hamar Kulturhus")."""
    aliases = aliases or {}
    strip = VENUE_WORDS | TOWNS | (towns or set())

    def stripped(f: str) -> str:
        return " ".join(t for t in f.split() if t not in strip)

    f = _fold(s)
    f = aliases.get(f, f)
    key = stripped(f)
    key = stripped(aliases.get(key, key))
    return key or f


def norm_url(url: str | None) -> str:
    """Comparable link: no scheme, lowercase host without 'www.' or a default
    port, no trailing slash, fragment, utm_* or apikey params. Ticketmaster
    hosts (any subdomain) become ticketmaster.<tld> and event links are
    reduced to their id. '' for a non-web link or a bare home page (no path
    and no query)."""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        p = urlsplit(url)
    except ValueError:
        return ""
    scheme = p.scheme.lower()
    try:
        host, port = (p.hostname or "").removeprefix("www."), p.port
    except ValueError:                     # bad port
        return ""
    if scheme not in ("http", "https") or not host:
        return ""
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        host = f"{host}:{port}"            # default ports dropped, others kept
    if (m := _TM_HOST_RE.search(host)):
        host = m.group(1)                  # any ticketmaster subdomain -> ticketmaster.<tld>
    path = re.sub(r"/{2,}", "/", p.path).rstrip("/")
    if host.startswith("ticketmaster.") and (m := _TM_EVENT_RE.match(path)):
        path = f"/event/{m.group(1)}"
    query = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                   if not k.lower().startswith("utm_") and k.lower() != "apikey")
    if not path and not query:
        return ""                          # bare home page: not an identity
    return host + path + ("?" + urlencode(query) if query else "")


def _is_tm_event(norm: str) -> bool:
    return bool(re.match(r"^ticketmaster\.[a-z.]+/event/[0-9A-Za-z]+$", norm))


# --- Oslo time without tzdata (not installed on Windows; stdlib only) -------

def _last_sunday(year: int, month: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def oslo_local(dt: datetime) -> datetime:
    """Europe/Oslo wall time: CET, CEST from last Sun of March to last Sun of
    October, switching at 01:00 UTC (EU rule, in force since 1996)."""
    u = dt.astimezone(timezone.utc)
    begin = datetime.combine(_last_sunday(u.year, 3), dtime(1), timezone.utc)
    end = datetime.combine(_last_sunday(u.year, 10), dtime(1), timezone.utc)
    return u + timedelta(hours=2 if begin <= u < end else 1)


def to_aware(dt: datetime) -> datetime:
    """A naive timestamp is taken as Oslo wall time (offset +01:00 or +02:00)."""
    if dt.tzinfo is not None:
        return dt
    for hours in (1, 2):
        cand = dt.replace(tzinfo=timezone(timedelta(hours=hours)))
        if oslo_local(cand).replace(tzinfo=None) == dt:
            return cand
    return dt.replace(tzinfo=timezone(timedelta(hours=1)))  # wall time in the DST gap


def _time_known(e: dict, start: datetime) -> bool:
    """Explicit flag if present; else, like the web server, a midnight start
    means a date-only listing."""
    if "time_known" in e:
        return bool(e["time_known"])
    return start.timetz().replace(tzinfo=None) != dtime(0, 0)


# --- rules ------------------------------------------------------------------

def _contains(short: str, long: str) -> bool:
    return f" {short} " in f" {long} "


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(a.split()), set(b.split())
    return len(sa & sb) / len(sa | sb) if sa | sb else 0.0


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _significant(tokens) -> list[str]:
    return sorted(t for t in tokens if len(t) >= SIGNIFICANT_MIN_LEN and t not in GENERIC
                  and t not in STOPWORDS and not t.isdigit())


class _Info:
    __slots__ = ("e", "start", "day", "known", "title", "tokens", "venue", "vkey",
                 "town", "source", "origin", "urls", "doors", "clock")

    def __init__(self, e: dict, aliases: dict[str, str] | None = None):
        self.e = e
        self.start = to_aware(datetime.fromisoformat(e["start"]))
        self.day = oslo_local(self.start).date()
        self.known = _time_known(e, self.start)
        self.title = norm_title(e.get("title"))
        self.tokens = set(self.title.split()) - STOPWORDS
        self.venue = norm_venue(e.get("venue"))
        self.town = _fold(e.get("municipality"))
        self.vkey = venue_key(e.get("venue"), aliases, {self.town} if self.town else None)
        self.source = e.get("source_id") or ""
        self.origin = self.source
        self.urls = {u for u in (norm_url(e.get("source_url")), norm_url(e.get("original_url")))
                     if u}
        # Doors times stated in the listing's text ("Dørene åpner 17.30"), and
        # every clock time in it (doors_match).
        self.doors = doors_times(e.get("description"))
        self.clock = clock_times(e.get("description"))


def _time(a: _Info, b: _Info) -> tuple[float, str | None, bool]:
    """(minutes apart, base time rule or None, cross-source time ok)."""
    minutes = abs((a.start - b.start).total_seconds()) / 60
    if not (a.known and b.known):
        return minutes, "same_day_time_unknown", True
    base = f"within_{MAX_MINUTES}_min" if minutes <= MAX_MINUTES else None
    return minutes, base, minutes <= CROSS_MAX_MINUTES


def _titles(a: _Info, b: _Info) -> dict:
    """Every title score, the base rule and the cross-source rule (None = no)."""
    jac, rat = _jaccard(a.title, b.title), _ratio(a.title, b.title)
    short, long = sorted((a.title, b.title), key=len)
    if jac >= TITLE_JACCARD:
        base = "jaccard"
    elif rat >= TITLE_RATIO:
        base = "ratio"
    elif len(short.split()) >= CONTAIN_MIN_TOKENS and _contains(short, long):
        base = "contains"
    else:
        base = None
    shared = a.tokens & b.tokens
    union = a.tokens | b.tokens
    smaller = min(len(a.tokens), len(b.tokens))
    cont = len(shared) / smaller if smaller else 0.0
    cjac = len(shared) / len(union) if union else 0.0
    sig = _significant(shared)
    sa, sb = set(_significant(a.tokens)), set(_significant(b.tokens))
    ss, sl = sorted((sa, sb), key=len)
    sig_subset = bool(ss) and ss <= sl     # shorter title's significant tokens all in the other
    enough = len(sig) >= 2 or sig_subset
    if enough and cont >= CROSS_CONTAIN:
        cross = "token_containment"
    elif enough and cjac >= CROSS_JACCARD:
        cross = "token_jaccard"
    else:
        cross = None
    return {"jaccard": jac, "ratio": rat, "containment": cont, "cross_jaccard": cjac,
            "significant": sig, "sig_subset": sig_subset, "base": base, "cross": cross}


def venue_rule(a: _Info, b: _Info, title_ratio: float | None = None) -> str | None:
    """Why the venues are compatible, or None. title_ratio=None disables the
    same-municipality fallback (the cross-source rule passes 1.0 only for a
    strong title at the same time, else None)."""
    if not a.venue or not b.venue:
        return "venue_missing"
    if _ratio(a.venue, b.venue) >= VENUE_RATIO:
        return "venue_ratio"
    vshort, vlong = sorted((a.venue, b.venue), key=len)
    if _contains(vshort, vlong):
        return "venue_contains"
    kshort, klong = sorted((a.vkey, b.vkey), key=len)
    if a.vkey == b.vkey or _ratio(a.vkey, b.vkey) >= VENUE_RATIO or _contains(kshort, klong):
        return "venue_alias"
    if (title_ratio is not None and a.town and a.town == b.town
            and title_ratio >= SAME_TOWN_TITLE_RATIO):
        return "same_municipality"
    return None


def _scores(minutes: float, t: dict, a: _Info, b: _Info) -> dict:
    v_rat = _ratio(a.venue, b.venue) if a.venue and b.venue else None
    return {"minutes_apart": round(minutes, 1), "title_jaccard": round(t["jaccard"], 3),
            "title_ratio": round(t["ratio"], 3),
            "title_containment": round(t["containment"], 3),
            "title_cross_jaccard": round(t["cross_jaccard"], 3),
            "venue_ratio": None if v_rat is None else round(v_rat, 3)}


def compare(a: _Info, b: _Info, ambiguous: set | None = None) -> dict | None:
    """Rule, scores and sub-rules if a and b are the same event, else None.

    `ambiguous` holds (source, day, url) triples that must not count as an
    identity link.
    """
    if a.day != b.day:
        return None
    minutes, base_time, cross_time = _time(a, b)
    t = _titles(a, b)
    bad = ambiguous or set()
    shared = sorted(u for u in a.urls & b.urls
                    if (a.source, a.day, u) not in bad and (b.source, b.day, u) not in bad)
    # A shared link needs some title agreement too, except a Ticketmaster event id.
    title_ok = bool(t["significant"] or t["base"] or t["cross"])
    shared = [u for u in shared if title_ok or _is_tm_event(u)]
    if shared and cross_time:
        return {"rule": "url_identity", "url": shared[0], "scores": _scores(minutes, t, a, b),
                "rules": {"time": base_time or f"within_{CROSS_MAX_MINUTES}_min",
                          "title": t["base"] or t["cross"] or "differs", "venue": "url"}}
    if base_time and t["base"]:
        venue = venue_rule(a, b, t["ratio"])
        if venue:
            return {"rule": "base", "scores": _scores(minutes, t, a, b),
                    "rules": {"time": base_time, "title": t["base"], "venue": venue}}
    if (a.source == b.source and a.known and b.known and minutes == 0
            and a.venue and b.venue and a.vkey == b.vkey and t["sig_subset"]):
        return {"rule": "same_source_exact", "scores": _scores(minutes, t, a, b),
                "rules": {"time": "same_start", "title": "significant_subset",
                          "venue": "same_venue_key"}}
    if a.origin != b.origin and cross_time and (t["base"] or t["cross"]):
        strong = bool(t["base"]) and a.known and b.known and minutes <= MAX_MINUTES
        venue = venue_rule(a, b, 1.0 if strong else None)
        if venue == "venue_missing" and not (a.known and b.known):
            venue = None                   # no venue AND no time: too little to go on
        if venue:
            return {"rule": "cross_source", "scores": _scores(minutes, t, a, b),
                    "rules": {"time": base_time or f"within_{CROSS_MAX_MINUTES}_min",
                              "title": t["base"] or t["cross"], "venue": venue}}
    return None


def _clock(dt: datetime) -> int:
    """Oslo wall time as minutes after midnight."""
    w = oslo_local(dt)
    return w.hour * 60 + w.minute


def _near(times, minute: int) -> bool:
    return any(abs(t - minute) <= DOORS_TOLERANCE for t in times)


def doors_match(a: _Info, b: _Info) -> tuple[dict, _Info] | None:
    """(result, show copy) if one of a, b lists the doors time of the other's
    show, else None. Used only in match()'s fallback pass, on events nothing
    else matched. All of: different sources, same day, both times known, at
    most DOORS_MAX_MINUTES apart, the base title rule, a named venue on both
    sides compatible without the same-town fallback, and a doors time STATED
    in a text equal (± DOORS_TOLERANCE min) to the EARLIER copy's start:
      - in the later (show) copy's text ("Dørene åpner 17.30" in the 19:00
        listing, the other listing at 17:30), or
      - in the earlier copy's own text, which then also names the later
        copy's start ("Dørene åpner 17.30, konserten starter 19.00").
    A doors phrase without a time, or with another time, never merges."""
    if a.origin == b.origin or a.day != b.day or not (a.known and b.known):
        return None
    early, late = sorted((a, b), key=lambda x: x.start)
    minutes = (late.start - early.start).total_seconds() / 60
    if not 0 < minutes <= DOORS_MAX_MINUTES:
        return None
    t = _titles(a, b)
    if not t["base"]:
        return None
    venue = venue_rule(a, b)
    if not venue or venue == "venue_missing":
        return None
    e_min, l_min = _clock(early.start), _clock(late.start)
    if _near(late.doors, e_min):
        where = "show_copy_text"
    elif _near(early.doors, e_min) and _near(early.clock, l_min):
        where = "doors_copy_text"
    else:
        return None
    return ({"rule": "doors_vs_show", "scores": _scores(minutes, t, a, b),
             "rules": {"time": f"doors_time_stated_in_{where}", "title": t["base"],
                       "venue": venue}}, late)


def _near_miss(a: _Info, b: _Info, linked: bool) -> dict | None:
    """Why a same-day cross-source pair that was kept apart came close, or None."""
    minutes, base_time, cross_time = _time(a, b)
    t = _titles(a, b)
    if linked:
        reason = "complete_linkage"        # matches, but not every cluster member
    elif t["base"] or t["cross"]:
        if not cross_time:
            reason = "time"
        elif venue_rule(a, b) is None:
            reason = "venue"
        else:
            return None
    else:
        close = [name for name, score, thr in (
                    ("title_jaccard", t["jaccard"], TITLE_JACCARD),
                    ("title_ratio", t["ratio"], TITLE_RATIO),
                    ("title_containment", t["containment"] if t["significant"] else 0.0,
                     CROSS_CONTAIN),
                    ("title_cross_jaccard", t["cross_jaccard"] if t["significant"] else 0.0,
                     CROSS_JACCARD))
                 if thr - NEAR_MISS_MARGIN <= score < thr]
        if not close:
            return None
        reason = "title_close:" + ",".join(close)
    return {"a": a.e.get("source_url"), "b": b.e.get("source_url"),
            "a_title": a.e.get("title"), "b_title": b.e.get("title"),
            "a_venue": a.e.get("venue"), "b_venue": b.e.get("venue"),
            "reason": reason, "scores": _scores(minutes, t, a, b)}


# harness.places rules that yield a real kommune ("unmapped" keeps a source town
# or region such as "Hadeland", "default" is a guess, "none" is empty).
KOMMUNE_RULES = {"postcode", "address_place", "source_town", "venue_place"}


def _fill(kept: dict, other: dict):
    for f in MERGE_FIELDS:
        if not kept.get(f) and other.get(f):
            kept[f] = other[f]
    # A municipality that is only the source's default ("Hamar" for a Hamar
    # kommune item with no place in it) gives way to a merged copy's real
    # kommune, never to an unmapped town or region.
    if (kept.get("municipality_rule") == "default" and other.get("municipality")
            and other.get("municipality_rule") in KOMMUNE_RULES):
        kept["municipality"] = other["municipality"]
        kept["municipality_rule"] = other["municipality_rule"]


def _end_of(m: _Info) -> datetime | None:
    """The copy's end as an instant if it says something: parses, and after
    the start (an end equal to the start, as some sources write when they
    have none, is no end). A date-only copy's end (23:59:59 of a date) only
    counts when it is on a later day than the start: a multi-day listing."""
    try:
        end = to_aware(datetime.fromisoformat(m.e["end"])) if m.e.get("end") else None
    except (TypeError, ValueError):
        return None
    if end is None or end <= m.start:
        return None
    if not m.known and oslo_local(end).date() <= m.day:
        return None
    return end


def _resolve_time(head: dict, head_info: _Info, others: list[_Info],
                  show: _Info | None = None) -> dict:
    """Start and end the merged event shows, when its copies disagree.

    The most specific consistent information wins; on a real disagreement
    the kept copy (most original source) wins, except that the doors time
    never wins over the show time and an event lasting several days is
    never shortened. A same-day span CAN shrink: if the copies end at
    different times on the start day, the start copy's end (or, if it
    has none, the first copy's with an end after the start) is kept even
    when another copy ends later that day (recorded as time_conflict).
    `others` is in priority order; `show` is the show copy of a doors_vs_show
    merge (None otherwise).
      start: the kept copy's, except (1) a doors_vs_show merge whose kept copy
             is the doors listing: the show copy's start (and end), and (2) a
             date-only kept copy: the first timed copy's start (and end).
      end:   the copy that gave the start; if it has none, the first copy
             (kept one first) whose end is after the published start (see
             _end_of: an end equal to the start, or a date-only 23:59:59 on
             the start day, is no end). An end before the published start
             is never published (it is set to None; an unparsable end is
             left as the source gave it). Then multi-day: if
             any copy ends on a later day than the published start and
             later than that end, the latest such end is published. If no
             copy has a usable end, the start copy's end stays as it is
             (None, or a date-only 23:59:59 that the web reads as unknown).
    Changes `head` in place. Returns {"time_from", "end_from"} (source URLs
    of dropped copies or None) and "conflicts": {dropped source_url:
    {"start"/"end": [published, other]}}, only where two copies with a known
    value disagree. "other" is the dropped copy's value, or, on the entry of
    the copy whose value replaced the kept copy's, the kept copy's own value.
    A date-only start never conflicts: it is just less specific.
    """
    info, time_from = head_info, None
    if show is not None and show is not head_info:
        info = show                          # kept copy is the doors listing: the show's time
    elif not head_info.known:
        info = next((m for m in others if m.known), head_info)
    if info is not head_info:
        time_from = info.e["source_url"]
        head["start"], head["end"] = info.e["start"], info.e.get("end")
        head["time_known"] = True
    start, end = info.start, _end_of(info)
    end_src = info if end is not None else None
    if end is None:              # the start's copy has no usable end: the first other one's
        for m in ([head_info] if info is not head_info else []) + others:
            cand = _end_of(m)
            if m is not info and cand is not None and cand > start:
                head["end"], end, end_src = m.e["end"], cand, m
                break
    if end is None and head.get("end"):     # an end before the published start: no end
        try:
            if to_aware(datetime.fromisoformat(head["end"])) < start:
                head["end"] = None
        except (TypeError, ValueError):
            pass                             # unparsable: left as the source gave it
    first_day = oslo_local(start).date()
    multi = [(x, m) for m in [head_info] + others
             if (x := _end_of(m)) is not None and oslo_local(x).date() > first_day]
    if multi:                                # never shorten a multi-day span
        x, m = max(multi, key=lambda xm: xm[0])
        if end is None or x > end:
            head["end"], end, end_src = m.e["end"], x, m
    own_end = _end_of(head_info)
    conflicts = {}
    for m in others:
        c = {}
        if m.known and info.known and m.start != start:
            c["start"] = [head["start"], m.e["start"]]
        elif m is info and head_info.known and head_info.start != start:
            c["start"] = [head["start"], head_info.e["start"]]
        m_end = _end_of(m)
        if end is not None and m_end is not None and m_end != end:
            c["end"] = [head["end"], m.e["end"]]
        elif m is end_src and own_end is not None and own_end != end:
            c["end"] = [head["end"], head_info.e["end"]]
        if c:
            conflicts[m.e["source_url"]] = c
    end_from = (end_src.e["source_url"] if end_src is not None
                and end_src is not head_info and end_src is not info else None)
    return {"time_from": time_from, "end_from": end_from, "conflicts": conflicts}


def _try_info(e: dict, aliases) -> _Info | None:
    try:
        return _Info(e, aliases)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _ambiguous_links(infos: list[_Info]) -> set:
    """(source, day, url) used by two or more events of one source on one day."""
    seen, bad = {}, set()
    for info in infos:
        for u in info.urls:
            k = (info.source, info.day, u)
            if k in seen and seen[k] is not info.e:
                bad.add(k)
            seen.setdefault(k, info.e)
    return bad


def match(events: list[dict], priority: list[str] | None = None,
          venue_aliases: dict[str, str] | None = None, overrides=None,
          ids: list[str] | None = None, trace: dict | None = None
          ) -> tuple[list[dict], dict]:
    """Merge fuzzy duplicates. Returns (kept events, report).

    `priority` lists source_ids, most original first; sources not in it come
    after, and ties go to input order. `venue_aliases` maps a venue name to
    the name it should compare as (both folded here, so case and æøå do not
    matter).

    An event joins a cluster only if it matches EVERY member already in it
    (complete linkage), so a later head change cannot pull in copies that do
    not match the new head, and A~B~C chains do not merge A with C. Each event
    is compared only with clusters on the same Oslo day, so cost stays small.
    Remaining order dependence: an event that could join two clusters joins
    the one created first, and greedy assignment means a different input order
    can split a borderline group differently.

    Never crashes on bad starts: an event whose start is missing or
    unparsable is passed through unmatched and listed in report["skipped"].
    A naive start is read as Oslo wall time.

    Admin `overrides` (rows {id, kind, a_id, b_id}; harness/stages/overrides.py)
    refer to `ids` (parallel to `events`, default harness.db.assign_ids):
    a split pair never shares a cluster; a merge pair's clusters are joined
    after matching (rule "admin_merge", any day; the event merged in may have
    an unparsable start, the one kept may not); prefer/merge pick the kept
    copy. A split pair kept apart on one day is listed as a near miss with
    reason "admin_split". Without overrides the result is unchanged.

    `trace`, if given, is filled with indices into `events`: "kept" (one per
    output event), "merged" ([{kept, dropped, entry}]), "near"
    ([{a, b, entry}]) and "skipped" ([index]).
    """
    ov = Overrides.build(overrides, events, ids)
    prio = {s: i for i, s in enumerate(priority or [])}
    aliases = {_fold(k): _fold(v) for k, v in (venue_aliases or {}).items() if k and v}

    def rank(i: int, e: dict) -> tuple:
        return (prio.get(e.get("source_id"), len(prio)), i)

    infos = [_try_info(e, aliases) for e in events]
    ambiguous = _ambiguous_links([x for x in infos if x is not None])
    index_of = {id(x): i for i, x in enumerate(infos) if x is not None}

    clusters = []   # {"head": _Info, "rank", "members": [(i, _Info)], "links": []}
    by_day: dict[date, list] = {}
    cluster_of: dict[int, int] = {}          # id(_Info) -> cluster index
    cluster_at: dict[int, int] = {}          # event index -> cluster index
    skipped, skipped_idx = [], []
    for i, (e, info) in enumerate(zip(events, infos)):
        if info is None:
            skipped.append(e.get("source_url"))
            skipped_idx.append(i)
            cluster_at[i] = len(clusters)
            clusters.append({"head": None, "e": e, "i": i, "members": [], "links": []})
            continue
        hit = None
        for c in by_day.get(info.day, []):
            if ov.apart([j for j, _ in c["members"]], [i]):
                continue                     # admin split: never in one cluster
            if all(compare(m, info, ambiguous) for _, m in c["members"]):
                hit = (c, compare(c["head"], info, ambiguous))
                break
        if hit is None:
            c = {"head": info, "rank": rank(i, e), "members": [(i, info)], "links": []}
            cluster_of[id(info)] = len(clusters)
            cluster_at[i] = len(clusters)
            clusters.append(c)
            by_day.setdefault(info.day, []).append(c)
            continue
        c, res = hit
        cluster_of[id(info)] = cluster_of[id(c["members"][0][1])]
        cluster_at[i] = cluster_of[id(info)]
        # (event that joined, cluster head it was compared with, result)
        c["links"].append((e, c["head"].e, res))
        c["members"].append((i, info))
        if rank(i, e) < c["rank"]:  # more original source: becomes the head
            c["head"], c["rank"] = info, rank(i, e)

    # Fallback pass, doors_vs_show: only events still alone in their cluster
    # that match NO other event of the day by the rules above, and only a pair
    # that is each other's one and only doors candidate. So it can never take
    # a copy that has a base / cross_source / ... match, and the input order
    # does not matter.
    gone: set[int] = set()                   # clusters folded into another one here
    for day, day_clusters in by_day.items():
        alone = [c for c in day_clusters if len(c["members"]) == 1]
        alone = [c for c in alone if not any(
            m is not c["head"] and compare(c["head"], m, ambiguous)
            for d in day_clusters for _, m in d["members"])]
        cand = {id(c): [(d, r) for d in alone if d is not c
                        and not ov.apart([c["members"][0][0]], [d["members"][0][0]])
                        and (r := doors_match(c["head"], d["head"])) is not None]
                for c in alone}
        for c in alone:
            if len(cand[id(c)]) != 1 or id(c) in gone:
                continue
            d, (res, show) = cand[id(c)][0]
            if len(cand[id(d)]) != 1 or id(d) in gone or c["rank"] > d["rank"]:
                continue                     # ambiguous; or handled from d's side
            (j, dinfo), ci = d["members"][0], cluster_of[id(c["head"])]
            c["members"].append((j, dinfo))
            c["links"].append((dinfo.e, c["head"].e, res))
            c["show"] = show
            cluster_of[id(dinfo)], cluster_at[j] = ci, ci
            gone.add(id(d))
        by_day[day] = [c for c in day_clusters if id(c) not in gone]

    # Admin merges: join b's cluster into a's. Clusters stay in place; the
    # absorbed one is marked in `into` and its events listed in extra[root].
    into: dict[int, int] = {}
    extra: dict[int, list] = {}              # root -> [(event index, override id)]

    def root(ci: int) -> int:
        while ci in into:
            ci = into[ci]
        return ci

    def own(ci: int) -> list[int]:
        c = clusters[ci]
        return [j for j, _ in c["members"]] if c["head"] is not None else [c["i"]]

    def group(ci: int) -> list[int]:
        return own(ci) + [j for j, _ in extra.get(ci, [])]

    for oid, a, b in ov.merges:              # in override order
        ra, rb = root(cluster_at[a]), root(cluster_at[b])
        if ra == rb or clusters[ra]["head"] is None or ov.apart(group(ra), group(rb)):
            continue                         # together already, no valid keeper, or split
        extra.setdefault(ra, []).extend([(j, oid) for j in own(rb)] + extra.pop(rb, []))
        into[rb] = ra
        for j in group(ra):
            if infos[j] is not None:
                cluster_of[id(infos[j])] = ra
    if into:  # an unparsable start an admin merged in is merged, not skipped
        folded = {clusters[ci]["i"] for ci in into if clusters[ci]["head"] is None}
        skipped = [u for i, u in zip(skipped_idx, skipped) if i not in folded]
        skipped_idx = [i for i in skipped_idx if i not in folded]

    kept, merged, kept_idx, traced = [], [], [], []
    for ci, c in enumerate(clusters):        # clusters are in first-seen order
        if ci in into or id(c) in gone:
            continue                         # merged into another cluster (admin, doors pass)
        if c["head"] is None:                # unparsable start: passed through
            kept.append({**c["e"], "also_listed_at": [c["e"].get("source_url")]})
            kept_idx.append(c["i"])
            continue
        via = dict(extra.get(ci, []))        # event index -> admin merge override id
        members = list(c["members"]) + [(j, infos[j]) for j in via if infos[j] is not None]
        absorbed = [j for j in via if infos[j] is None]   # merged-in unparsable starts
        head_info = c["head"]
        if via:
            head_info = min(members, key=lambda im: rank(im[0], im[1].e))[1]
        if ov.prefer:
            order = [j for j, _ in sorted(members, key=lambda im: rank(im[0], im[1].e))]
            head_info = infos[ov.keeper(order, index_of[id(head_info)])]
        keeper = head_info.e
        head = dict(keeper)
        others = sorted(((i, m) for i, m in members if m is not head_info),
                        key=lambda im: rank(im[0], im[1].e))
        for _, m in others:
            _fill(head, m.e)
        for j in absorbed:
            _fill(head, events[j])
        # The start and end the event shows when copies disagree (_resolve_time).
        when = _resolve_time(head, head_info, [m for _, m in others], c.get("show"))
        time_from = when["time_from"]
        copies = [keeper] + [m.e for _, m in others] + [events[j] for j in absorbed]
        conflict = len({bool(x.get("cancelled")) for x in copies}) > 1
        if conflict:  # never hide a cancellation from users
            head["cancelled"] = True
        head["also_listed_at"] = list(dict.fromkeys(x.get("source_url") for x in copies))
        kept.append(head)
        kept_idx.append(index_of[id(head_info)])

        # One report entry per dropped copy, with the comparison that pulled it in
        # (the cluster's first event never "joined", so it uses the first link).
        dropped = [(i, m.e) for i, m in others] + [(j, events[j]) for j in absorbed]
        head_via = via.get(index_of[id(head_info)])   # keeper came in by an admin merge
        for i, de in dropped:
            link = None
            if i not in via and head_via is None:
                link = next((l for l in c["links"] if l[0] is de),
                            c["links"][0] if c["links"] else None)
            if link is None:                 # in this cluster through an admin merge
                oid = via.get(i, head_via if head_via is not None
                              else next(iter(via.values()), None))
                link = (de, keeper, {"rule": "admin_merge", "override_id": oid})
            entry = {"kept": keeper["source_url"], "dropped": de.get("source_url"),
                     "kept_source": keeper.get("source_id"),
                     "dropped_source": de.get("source_id"),
                     "kept_title": keeper["title"], "dropped_title": de.get("title"),
                     "compared": [link[1].get("source_url"), link[0].get("source_url")],
                     **link[2]}
            if conflict:
                entry["cancelled_conflict"] = True
            if time_from is not None and time_from == de.get("source_url"):
                entry["time_taken_from_dropped"] = True
            if when["end_from"] is not None and when["end_from"] == de.get("source_url"):
                entry["end_taken_from_dropped"] = True
            if de.get("source_url") in when["conflicts"]:
                # Admin can see it: published value first, then this copy's.
                entry["time_conflict"] = when["conflicts"][de["source_url"]]
            merged.append(entry)
            traced.append({"kept": index_of[id(head_info)], "dropped": i, "entry": entry})

    # Near misses: same-day pairs from different sources left in different
    # clusters, plus any same-day pair an admin split kept apart.
    near, near_idx = [], []
    for day_clusters in by_day.values():
        members = [m for c in day_clusters for _, m in c["members"]]
        for x in range(len(members)):
            for y in range(x + 1, len(members)):
                a, b = members[x], members[y]
                if cluster_of[id(a)] == cluster_of[id(b)]:
                    continue
                split = ov.apart([index_of[id(a)]], [index_of[id(b)]])
                if a.origin == b.origin and not split:
                    continue
                if split:
                    nm = {**_near_miss(a, b, True), "reason": "admin_split"}
                else:
                    nm = _near_miss(a, b, compare(a, b, ambiguous) is not None)
                if nm:
                    near.append(nm)
                    near_idx.append({"a": index_of[id(a)], "b": index_of[id(b)], "entry": nm})

    if trace is not None:
        trace.update(kept=kept_idx, merged=traced, near=near_idx, skipped=skipped_idx)

    by_rule: dict[str, int] = {}
    for m in merged:
        by_rule[m["rule"]] = by_rule.get(m["rule"], 0) + 1
    report = {"input": len(events), "output": len(kept),
              "removed": len(events) - len(kept),
              "thresholds": {"max_minutes": MAX_MINUTES, "title_jaccard": TITLE_JACCARD,
                             "title_ratio": TITLE_RATIO,
                             "contain_min_tokens": CONTAIN_MIN_TOKENS,
                             "venue_ratio": VENUE_RATIO,
                             "same_town_title_ratio": SAME_TOWN_TITLE_RATIO,
                             "cross_max_minutes": CROSS_MAX_MINUTES,
                             "cross_containment": CROSS_CONTAIN,
                             "cross_jaccard": CROSS_JACCARD,
                             "near_miss_margin": NEAR_MISS_MARGIN,
                             "doors_max_minutes": DOORS_MAX_MINUTES},
              "priority": list(priority or []), "venue_aliases": aliases,
              "merged_by_rule": by_rule, "skipped": skipped, "merged": merged,
              "near_misses": near}
    return kept, report
