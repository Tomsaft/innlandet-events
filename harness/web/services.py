"""Entur (geocoder, journey planner) and MET Norway (Yr forecast) clients.

Both are public, open-data APIs. Entur asks for an ET-Client-Name header;
MET asks for an identifying User-Agent with contact info and for clients to
cache until the Expires header. Nothing about the user is sent or stored:
only the chosen starting point, which the user typed or clicked.

Dependency failures (exam 3.3, class 2; docs/stress-deps.md) end as a
ServiceError with a "... unavailable: ..." message, never as a KeyError,
IndexError or TypeError (which the web handler would report as 400, 404 or 500):
- every answer is checked before use (shape, time order, sanity bounds), and
  a 200 OK that is malformed is treated like an outage;
- a per-endpoint circuit breaker stops calling a service for a while after
  repeated service faults, or for its Retry-After on a 429/503 (Breaker);
  errors we cause ourselves never count;
- Yr serves the last good forecast, marked stale, for up to STALE_MAX_S when
  MET fails, and clamps the Expires header to a sane cache lifetime.
"""
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

GEOCODER = "https://api.entur.io/geocoder/v1/autocomplete"
JOURNEY = "https://api.entur.io/journey-planner/v3/graphql"
FORECAST = "https://api.met.no/weatherapi/locationforecast/2.0/compact"

TRIP_QUERY = """
query($from: Location!, $to: Location!, $dt: DateTime!, $n: Int!, $arriveBy: Boolean!) {
  trip(from: $from, to: $to, dateTime: $dt, arriveBy: $arriveBy, numTripPatterns: $n) {
    tripPatterns {
      expectedStartTime expectedEndTime duration walkDistance
      legs {
        mode distance expectedStartTime expectedEndTime
        fromPlace { name } toPlace { name }
        line { publicCode name }
      }
    }
  }
}
"""

# Sanity bounds for what the services send.
TEMP_RANGE = (-60.0, 50.0)              # Norway's records: -51.4 C and 35.6 C
WIND_MAX = 75.0                         # m/s; the Norwegian record gust is about 71 m/s
NORWAY_BOX = (57.0, 82.0, -10.0, 35.0)  # lat min/max, lon min/max, incl. Svalbard, Jan Mayen
# Cache lifetime for a forecast when Expires is missing, garbage, more than
# CACHE_MAX_S ahead (default) or in the past, e.g. clock skew (minimum).
CACHE_DEFAULT_S, CACHE_MIN_S, CACHE_MAX_S = 600, 60, 6 * 3600
# How old the last good forecast may be when MET fails. MET's long-range
# slots are 6 h wide, so a forecast up to 6 h old still covers the same slots.
STALE_MAX_S = 6 * 3600
# Circuit breaker: after BREAKER_FAILS service faults in a row, or at once on
# a 429, no calls for BREAKER_COOLDOWN_S (or Retry-After, at most
# RETRY_AFTER_MAX_S). Only service faults count (see service_fault): timeouts,
# connection errors, non-JSON, 5xx, 429 and 403. 403 counts because both
# services answer it for our client identity (MET: the User-Agent; Entur: the
# ET-Client-Name), which is the same for every request, so it cannot be one
# user's doing and retrying at full rate only makes a block worse. Other 4xx
# and errors raised before sending (e.g. InvalidJSONError for a NaN
# coordinate) are ours and never count.
BREAKER_FAILS, BREAKER_COOLDOWN_S, RETRY_AFTER_MAX_S = 3, 60, 900
# A trial call that never reports back (a bug) frees the trial slot after
# this long; longer than the longest timeout (20 s).
PROBE_S = 30
# GraphQL error classes that mean our query or variables are wrong, not Entur.
OUR_GRAPHQL_ERRORS = {"ValidationError", "InvalidSyntax"}
# A stop id we pass on to Entur as a place; anything else (the id comes from
# the user's query string) is ignored and the coordinates are used, so a
# crafted id cannot make Entur fail and count against the breaker.
# [0-9], not \d: \d also matches non-ASCII digits (Arabic-Indic, fullwidth, ...).
NSR_ID = re.compile(r"NSR:(StopPlace|Quay):[0-9]+")


class ServiceError(Exception):
    """An outside service failed or is not configured; shown to the user."""


class BadAnswer(ValueError):
    """A 200 OK whose content cannot be used (malformed or implausible)."""


class Breaker:
    """Per-endpoint circuit breaker on time.monotonic.

    closed: calls go through. open (BREAKER_FAILS service faults in a row, or
    a 429/503 with Retry-After): check() answers "unavailable" without a call.
    half-open (the pause is over): exactly one request gets through as the
    trial call, the others still get "unavailable"; success closes it, any
    fault reopens it for BREAKER_COOLDOWN_S (or a longer new Retry-After),
    however it was opened; a neutral answer (our own error) frees the trial
    slot. state() is the read-only kill-switch view."""

    def __init__(self, name: str, what: str):
        self.name, self.what = name, what
        self.fails, self.until, self.opened, self.probe_until = 0, 0.0, 0, 0.0
        self._lock = threading.Lock()

    def check(self):
        with self._lock:
            now = time.monotonic()
            left = self.until - now
            if left > 0:
                msg = (f"is paused for {math.ceil(left)} s after repeated failures or a "
                       "rate limit (we do not call it until then)")
            elif self.until and self.probe_until > now:
                msg = "is being retried by another request after a pause; try again shortly"
            else:
                if self.until:                         # half-open: this is the trial call
                    self.probe_until = now + PROBE_S
                return
        raise ServiceError(f"{self.what} unavailable: {self.name} {msg}.")

    def failure(self, wait: float | None = None):
        """A service fault. wait: seconds from Retry-After (or the 429 default);
        None, 0 or negative (a date in the past) -> the fails-in-a-row rule.
        A fault after the breaker has been open (a failed trial call, or one
        that was in flight) reopens it for at least BREAKER_COOLDOWN_S, even if
        fails is still below the limit (e.g. after a Retry-After pause)."""
        with self._lock:
            was_open = bool(self.until)
            self.fails += 1
            self.probe_until = 0.0
            if wait is not None and wait <= 0:
                wait = None
            if wait is None and (self.fails >= BREAKER_FAILS or was_open):
                wait = BREAKER_COOLDOWN_S
            elif wait is not None and was_open:
                wait = max(wait, BREAKER_COOLDOWN_S)
            if wait:
                self.until = time.monotonic() + min(max(wait, 1.0), RETRY_AFTER_MAX_S)
                self.opened += 1

    def success(self):
        with self._lock:
            self.fails, self.until, self.probe_until = 0, 0.0, 0.0

    def neutral(self):
        """The call said nothing about the service's health (our own error)."""
        with self._lock:
            self.probe_until = 0.0

    def bad(self, e: Exception) -> str:
        """Count a malformed answer as a fault; returns the message for the user."""
        self.failure()
        return f"{self.what} unavailable: {self.name} sent an unusable answer ({e})."

    def state(self) -> dict:
        with self._lock:
            now = time.monotonic()
            state = "open" if self.until > now else "half_open" if self.until else "closed"
            return {"name": self.name, "state": state, "fails_in_a_row": self.fails,
                    "times_opened": self.opened,
                    "open_for_s": max(0, math.ceil(self.until - now))}


def _retry_after(resp) -> float | None:
    """Seconds from a Retry-After header (delta seconds or HTTP date), else None.
    Can be 0 or negative (a date in the past); Breaker.failure handles that."""
    v = (resp.headers.get("Retry-After") or "").strip() if resp is not None else ""
    if v.isascii() and v.isdigit():        # str.isdigit alone accepts e.g. "²"
        try:
            return float(v)
        except ValueError:
            return None
    try:
        return _http_date(v) - time.time()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _http_date(v: str) -> float:
    """Timestamp of an HTTP date. A "-0000" zone gives a naive datetime, which
    .timestamp() would read as local time: HTTP dates are UTC, so treat it so."""
    d = parsedate_to_datetime(v)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _describe(e: requests.RequestException, timeout: int) -> str:
    """Short reason without the URL (URLs can hold what the user typed)."""
    if isinstance(e, requests.JSONDecodeError):
        return "sent an answer that is not JSON"
    if isinstance(e, requests.Timeout):
        return f"did not answer within {timeout} s"
    if isinstance(e, requests.ConnectionError):
        return "could not be reached"
    code = getattr(getattr(e, "response", None), "status_code", None)
    if code == 429:
        return "is rate limiting us (HTTP 429)"
    if code == 403:
        return "refused the request (HTTP 403)"
    return f"answered HTTP {code}" if code else f"could not be asked ({type(e).__name__})"


SERVICE_FAULTS = (requests.Timeout, requests.ConnectionError, requests.JSONDecodeError,
                  requests.TooManyRedirects, requests.exceptions.ChunkedEncodingError,
                  requests.exceptions.ContentDecodingError)


def service_fault(e: requests.RequestException, status: int | None) -> bool:
    """True if the service is at fault (counts for the breaker), False if we are."""
    if status is not None:
        return status >= 500 or status in (403, 429)
    return isinstance(e, SERVICE_FAULTS)


def _fetch_json(breaker: Breaker, call, timeout: int):
    """(response, parsed JSON) of call(), or ServiceError. Service faults are
    told to the breaker, our own errors are not; the caller reports success
    after its own checks."""
    breaker.check()
    try:
        r = call()
        r.raise_for_status()
        return r, r.json()
    except requests.RequestException as e:
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
        if service_fault(e, status):
            wait = _retry_after(resp) if status in (429, 503) else None
            if status == 429 and wait is None:
                wait = BREAKER_COOLDOWN_S
            breaker.failure(wait)
        else:
            breaker.neutral()
        raise ServiceError(f"{breaker.what} unavailable: {breaker.name} "
                           f"{_describe(e, timeout)}.") from e


def in_norway(lat: float, lon: float) -> bool:
    return NORWAY_BOX[0] <= lat <= NORWAY_BOX[1] and NORWAY_BOX[2] <= lon <= NORWAY_BOX[3]


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def check_places(data) -> list[dict]:
    """Geocoder features -> places. Hits outside Norway are left out: a user
    typing a foreign place is not a service fault, so the answer may be [].
    Hits without usable coordinates are left out; if every hit lacks them:
    BadAnswer (a malformed answer)."""
    feats = data.get("features") if isinstance(data, dict) else None
    if not isinstance(feats, list):
        raise BadAnswer("no 'features' list")
    out, bad = [], 0
    for f in feats:
        try:
            lon, lat = (float(c) for c in f["geometry"]["coordinates"][:2])
            place = {"id": str(f["properties"]["id"]), "name": str(f["properties"]["label"]),
                     "lat": lat, "lon": lon}
            if not (math.isfinite(lat) and math.isfinite(lon)):
                raise ValueError
        except (KeyError, TypeError, ValueError, IndexError):
            bad += 1
            continue
        if in_norway(lat, lon):
            out.append(place)
    if bad and not out:
        raise BadAnswer(f"none of its {bad} place(s) has usable coordinates")
    return out


def check_trips(data, deadline: datetime, arrive_by: bool) -> tuple[list[dict], list[str]]:
    """(usable trip patterns, reasons for the rejected ones). Rejected: a
    pattern that ends before it starts, or (arrive_by) arrives after
    `deadline`, the event start, or (return) leaves before `deadline`, the
    event end. A trip later than the arrive-by time but before the start is
    kept: delays happen. BadAnswer only for a malformed answer: no
    tripPatterns list, or patterns without times/legs and none usable.
    An empty list is a legitimate answer (no connection found)."""
    try:
        patterns = data["data"]["trip"]["tripPatterns"]
    except (KeyError, TypeError):
        raise BadAnswer("no data.trip.tripPatterns") from None
    if not isinstance(patterns, list):
        raise BadAnswer("tripPatterns is not a list")
    good, why, malformed = [], [], 0
    for p in patterns:
        try:
            s = datetime.fromisoformat(p["expectedStartTime"])
            e = datetime.fromisoformat(p["expectedEndTime"])
            if not isinstance(p["legs"], list) or (s.tzinfo is None) != (e.tzinfo is None):
                raise TypeError
        except (KeyError, TypeError, ValueError):
            malformed += 1
            why.append("has no usable start/end time or legs")
            continue
        d = deadline
        if (d.tzinfo is None) != (s.tzinfo is None):   # local times of the same listing
            d = d.replace(tzinfo=s.tzinfo)
        if e < s:
            why.append("ends before it starts")
        elif arrive_by and e > d:
            why.append("arrives after the event starts")
        elif not arrive_by and s < d:
            why.append("leaves before the event ends")
        else:
            good.append(p)
    if malformed and not good:
        raise BadAnswer(f"none of its {len(why)} trip(s) is usable: one {why[0]}")
    return good, why


def check_forecast(data, now: float, oldest_start_s: float = 3 * 3600):
    """BadAnswer unless the forecast is usable at `now` (a timestamp): a
    non-empty, time-ordered timeseries; every slot with a time zone,
    well-formed next_1_hours/next_6_hours blocks (if any) and an
    air_temperature in TEMP_RANGE (wind, if given, in 0..WIND_MAX); starting
    at most oldest_start_s before now (MET starts at the current hour) and
    ending after it. Validates everything Yr._slots reads."""
    try:
        series = data["properties"]["timeseries"]
    except (KeyError, TypeError):
        raise BadAnswer("no properties.timeseries") from None
    if not isinstance(series, list) or not series:
        raise BadAnswer("empty timeseries")
    prev = None
    for t in series:
        try:
            when = datetime.fromisoformat(t["time"])
            details = t["data"]["instant"]["details"]
            temp, wind = details["air_temperature"], details.get("wind_speed")
            for k in ("next_1_hours", "next_6_hours"):
                block = t["data"].get(k, {})
                if not (isinstance(block, dict) and isinstance(block.get("summary", {}), dict)
                        and isinstance(block.get("details", {}), dict)):
                    raise TypeError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise BadAnswer("a time slot without a time or an air_temperature, or with a "
                            "malformed next_1_hours/next_6_hours block") from None
        if when.tzinfo is None:
            raise BadAnswer(f"time {t['time']} has no time zone")
        if not _number(temp) or not TEMP_RANGE[0] <= temp <= TEMP_RANGE[1]:
            raise BadAnswer(f"air_temperature {temp!r} at {t['time']} is not plausible")
        if wind is not None and (not _number(wind) or not 0 <= wind <= WIND_MAX):
            raise BadAnswer(f"wind_speed {wind!r} at {t['time']} is not plausible")
        if prev and when <= prev:
            raise BadAnswer("time slots are not in order")
        prev = when
    if prev.timestamp() <= now:
        raise BadAnswer(f"out of date: its last time slot ({series[-1]['time']}) is in the past")
    if datetime.fromisoformat(series[0]["time"]).timestamp() < now - oldest_start_s:
        raise BadAnswer(f"out of date: it starts at {series[0]['time']}")


def _cache_until(r, now: float) -> float:
    """Expires, clamped: missing, garbage or more than CACHE_MAX_S ahead ->
    now + CACHE_DEFAULT_S; never less than now + CACHE_MIN_S (an Expires in
    the past would otherwise refetch on every request). The > CACHE_MAX_S
    rule refetches sooner than such an Expires says: a deliberate, small
    departure from MET's "respect Expires" (docs/stress-deps.md)."""
    try:
        exp = _http_date(r.headers["Expires"])
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        exp = None
    if exp is None or exp > now + CACHE_MAX_S:
        exp = now + CACHE_DEFAULT_S
    return max(exp, now + CACHE_MIN_S)


class Entur:
    def __init__(self, client_name: str, focus: dict):
        self.s = requests.Session()
        self.s.headers["ET-Client-Name"] = client_name
        self.focus = focus
        self.geo_breaker = Breaker("Entur place search", "Place search")
        self.trip_breaker = Breaker("Entur journey planner", "Travel info")

    def places(self, text: str, size: int = 6) -> list[dict]:
        b = self.geo_breaker
        _, data = _fetch_json(b, lambda: self.s.get(GEOCODER, timeout=10, params={
            "text": text, "size": size, "lang": "no",
            "focus.point.lat": self.focus["lat"],
            "focus.point.lon": self.focus["lon"]}), 10)
        try:
            out = check_places(data)
        except BadAnswer as e:
            raise ServiceError(b.bad(e)) from None
        b.success()
        return out

    def trips(self, origin: dict, dest: dict, when: datetime, n: int,
              arrive_by: bool = True, rejected: list | None = None,
              deadline: datetime | None = None) -> list[dict]:
        """Trips arriving by `when` (arrive_by=True) or departing after it (False).
        Patterns that fail check_trips against `deadline` (default `when`; the
        App passes the event start / end) are left out; their reasons are
        added to `rejected` when it is given. Rejected trips are not a service
        fault: if none is left, the answer is unavailable but not counted."""
        def location(p):
            loc = {"name": p["name"]}
            if NSR_ID.fullmatch(str(p.get("id", ""))):
                loc["place"] = p["id"]
            else:
                loc["coordinates"] = {"latitude": p["lat"], "longitude": p["lon"]}
            return loc

        variables = {"from": location(origin), "to": location(dest),
                     "dt": when.isoformat(), "n": n, "arriveBy": arrive_by}
        b = self.trip_breaker
        _, data = _fetch_json(b, lambda: self.s.post(
            JOURNEY, timeout=20, json={"query": TRIP_QUERY, "variables": variables}), 20)
        try:
            if not isinstance(data, dict):
                raise BadAnswer("not a JSON object")
            errors = data.get("errors")
            if errors:
                first = errors[0] if isinstance(errors, list) and errors else {}
                first = first if isinstance(first, dict) else {}
                ext = first.get("extensions")
                kind = ext.get("classification") if isinstance(ext, dict) else None
                if kind in OUR_GRAPHQL_ERRORS:
                    b.neutral()                    # our query or variables, not Entur
                else:
                    b.failure()
                raise ServiceError("Travel info unavailable: Entur journey planner reported "
                                   f"an error ({str(first.get('message') or 'no message')[:200]}).")
            good, why = check_trips(data, deadline or when, arrive_by)
        except BadAnswer as e:
            raise ServiceError(b.bad(e)) from None
        b.success()                                # Entur answered properly
        if why and not good:
            raise ServiceError("Travel info unavailable: Entur journey planner found no trip "
                               f"that fits the event (of {len(why)}, the first {why[0]}).")
        if rejected is not None:
            rejected.extend(why)
        return good


class Yr:
    """MET Norway Locationforecast, cached per location until Expires (clamped)."""

    def __init__(self):
        self.s = requests.Session()
        # key -> (cache until, fetched at, data). Kept after it expires: it is
        # the last good forecast if MET then fails.
        self._cache: dict[tuple, tuple[float, float, dict]] = {}
        self._lock = threading.Lock()
        self.breaker = Breaker("MET Norway", "Weather")

    def _forecast(self, lat: float, lon: float) -> tuple[dict, float | None]:
        """(forecast, None) when fresh, or (last good forecast, its age in s)
        when MET fails and that forecast is at most STALE_MAX_S old."""
        contact = os.environ.get("CRAWLER_CONTACT")
        if not contact:
            raise ServiceError("Weather is off: set CRAWLER_CONTACT before "
                               "`python run.py serve` (MET Norway requires contact info).")
        # MET terms: at most 4 decimals in coordinates.
        key = (round(lat, 4), round(lon, 4))
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
        if hit and hit[0] > now:
            return hit[2], None
        b = self.breaker
        try:
            r, data = _fetch_json(b, lambda: self.s.get(
                FORECAST, timeout=10, params={"lat": key[0], "lon": key[1]},
                headers={"User-Agent": "innlandet-events-student-project "
                         f"(KIUA2003, University of Inland Norway; contact: {contact})"}), 10)
            try:
                check_forecast(data, now)
            except BadAnswer as e:
                raise ServiceError(b.bad(e)) from None
        except ServiceError:
            if hit and now - hit[1] <= STALE_MAX_S:
                try:
                    # still reaches past now; it started up to STALE_MAX_S + 3 h ago
                    check_forecast(hit[2], now, STALE_MAX_S + 3 * 3600)
                    return hit[2], now - hit[1]
                except BadAnswer:
                    pass
            raise
        b.success()
        with self._lock:
            self._cache[key] = (_cache_until(r, now), now, data)
        return data, None

    def at(self, lat: float, lon: float, start: datetime, end: datetime) -> dict:
        """Forecast for the event: the slot nearest the start plus a strip around it.
        `stale` is true when MET failed and this is the last good forecast,
        then `stale_age_s` says how old it is."""
        data, age = self._forecast(lat, lon)
        # check_forecast has validated everything _slots reads, so an exception
        # here is our bug: it propagates and is not blamed on MET. The handler
        # then answers 400 for a KeyError/ValueError (its request-parsing catch,
        # a known limit), 404 "unknown event" for an IndexError (a LookupError)
        # and 500 for anything else; MCP says "internal error".
        out = self._slots(data["properties"]["timeseries"], start, end)
        out["stale"] = age is not None
        if age is not None:
            out["stale_age_s"] = int(age)
        return out

    @staticmethod
    def _slots(series: list, start: datetime, end: datetime) -> dict:
        now = datetime.now(timezone.utc)
        last = datetime.fromisoformat(series[-1]["time"])
        days = (start.date() - now.astimezone(start.tzinfo).date()).days
        if start > last + timedelta(hours=6):
            return {"available": False, "days_until": days,
                    "forecast_until": last.isoformat()}

        slots = []
        for t in series:
            when = datetime.fromisoformat(t["time"])
            nxt = t["data"].get("next_1_hours") or t["data"].get("next_6_hours") or {}
            slots.append({
                "time": when.isoformat(),
                "symbol": nxt.get("summary", {}).get("symbol_code", ""),
                "temp": t["data"]["instant"]["details"].get("air_temperature"),
                "wind": t["data"]["instant"]["details"].get("wind_speed"),
                "precip": nxt.get("details", {}).get("precipitation_amount"),
                "hours": 1 if "next_1_hours" in t["data"] else 6,
            })
        nearest = min(slots, key=lambda s: abs(datetime.fromisoformat(s["time"]) - start))
        lo, hi = start - timedelta(hours=3), max(end, start) + timedelta(hours=3)
        strip = [s for s in slots if lo <= datetime.fromisoformat(s["time"]) <= hi]
        # Our own rule of thumb from docs/plan.md, not an official MET scale.
        confidence = "high" if days <= 2 else "medium" if days <= 5 else "low"
        return {"available": True, "days_until": days, "confidence": confidence,
                "at_start": nearest, "strip": strip or [nearest]}
