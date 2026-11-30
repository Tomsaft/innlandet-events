"""Stress test, perturbation class 2: dependency failure (KIUA-2003 exam 3.3).

`python run.py stress --deps [--no-repair]` runs every case of
fixtures/stress/dependency.json against the real web code, offline:

- the Entur and Yr clients get a FakeSession instead of requests.Session, which
  answers from the case's script (an outage, a rate limit, a 200 OK with bad
  content, a slow answer, ...); real network access is blocked for the run;
- a fixed clock (the fixture's "now") replaces time.time and datetime.now in
  the service code, so caches, Retry-After and "is this forecast stale" do
  not depend on the date, and a timeout costs simulated seconds, not real ones;
- every step goes through the HTTP handler of harness/web/server.py (called
  in-process, no socket, no `run.py serve`) and, in a second fresh run of the
  same case, through the MCP tools of harness/mcp_server.py.

Each answer is classified by our own independent checks (see `classify`):
ok, ok_approx (venue at the town-centre fallback), stale (last good forecast,
marked), no_trips / no_places, not_in_forecast, unavailable (a 502 or MCP
error that names the service), bad_request (400), crash (500 / MCP internal
error), unknown_event (404 for an event that exists), unclear_error, wrong_data (a 200 whose content fails the sanity
checks: shown to the user as fact). A step passes when the outcome is the
expected one; a case passes when every step passes in both runs and the
case's call limits hold (no hammering a rate-limited API, no stale cache).

--no-repair uses harness/stress_deps_baseline.py (the code before the
repair, copied verbatim), so the same harness gives the before and after.

Writes only out/stress/deps_<repair|norepair>.json/.txt (old ones archived
first). Never touches out/events.db. Exit code 1 on any FAIL.
"""
import contextlib
import io
import json
import json as _json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlparse

import requests
import yaml

from harness import stress_deps_baseline as baseline
from harness.archive import keep, run_stamp
from harness.mcp_server import BevegTools
from harness.web import services
from harness.web.server import App, make_handler

FIXTURE = Path("fixtures/stress/dependency.json")
WEB_CONFIG = Path("config/web.yaml")
OUT_DIR = Path("out/stress")
ENDPOINTS = {services.GEOCODER: "geocoder", services.JOURNEY: "journey",
             services.FORECAST: "met"}
SERVICE_WORDS = ("met norway", "entur", "weather", "travel")
# The judge's own sanity bounds (independent of the repair's).
TEMP_RANGE = (-60.0, 50.0)                     # Norway: record low -51.4, high 35.6
NORWAY = (57.0, 82.0, -10.0, 35.0)             # lat min/max, lon min/max (incl. Svalbard)
REASONS = {200: "OK", 403: "Forbidden", 429: "Too Many Requests",
           500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable"}


# --- clock -------------------------------------------------------------------

class Clock:
    """Fixed, hand-advanced time. `waited` sums the simulated time spent
    waiting for slow or timed-out answers."""

    def __init__(self):
        self.t = self.waited = 0.0

    def reset(self, t: float):
        self.t, self.waited = t, 0.0

    def time(self) -> float:
        return self.t

    def wait(self, seconds: float):
        self.t += seconds
        self.waited += seconds


def _frozen_datetime(clock: Clock):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock.t, tz)
    return FrozenDatetime


@contextlib.contextmanager
def patched(clock: Clock):
    """Clock into the service code, network off, a dummy CRAWLER_CONTACT
    (it only reaches the fake session)."""
    fakes = {"time": SimpleNamespace(time=clock.time, monotonic=clock.time),
             "datetime": _frozen_datetime(clock)}
    saved = [(m, n, getattr(m, n)) for m in (services, baseline) for n in fakes if hasattr(m, n)]
    for m, n, _ in saved:
        setattr(m, n, fakes[n])
    real_request = requests.Session.request

    def no_network(self, *a, **k):
        raise AssertionError("the dependency stress test must not use the network")

    requests.Session.request = no_network
    contact = os.environ.get("CRAWLER_CONTACT")
    os.environ["CRAWLER_CONTACT"] = "offline-stress-test"
    try:
        yield
    finally:
        for m, n, v in saved:
            setattr(m, n, v)
        requests.Session.request = real_request
        if contact is None:
            os.environ.pop("CRAWLER_CONTACT", None)
        else:
            os.environ["CRAWLER_CONTACT"] = contact


# --- fake service answers ----------------------------------------------------

def _z(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def forecast_doc(now_ts: float, event_start: datetime, shift_h: int = 0, where: str = "all",
                 drop: str | None = None, bad_next: bool = False, **opts) -> dict:
    """A Locationforecast 2.0 compact answer: hourly for 60 h from the current
    hour, then 6-hourly to 216 h (as MET does). shift_h moves the whole series
    (negative = old). opts "temp": a value, null or "missing", put at every
    slot (where "all") or only at the slot of the event start ("event").
    bad_next: the next_1_hours block of the event slot is a string."""
    base = (datetime.fromtimestamp(now_ts, timezone.utc).replace(minute=0, second=0, microsecond=0)
            + timedelta(hours=shift_h))
    series = []
    for i, h in enumerate([*range(0, 60), *range(60, 217, 6)]):
        t = base + timedelta(hours=h)
        details = {"air_pressure_at_sea_level": 1012.0, "air_temperature": round(1.5 + (i % 7) * 0.4, 1),
                   "cloud_area_fraction": 80.0, "relative_humidity": 85.0,
                   "wind_from_direction": 200.0, "wind_speed": round(2.0 + (i % 5) * 0.6, 1)}
        nxt = "next_1_hours" if h < 60 else "next_6_hours"
        data = {"instant": {"details": details},
                nxt: {"summary": {"symbol_code": "cloudy"}, "details": {"precipitation_amount": 0.0}}}
        if bad_next and t == event_start.astimezone(timezone.utc):
            data[nxt] = "garbage"
        if "temp" in opts and (where == "all" or t == event_start.astimezone(timezone.utc)):
            if opts["temp"] == "missing":
                del details["air_temperature"]
            else:
                details["air_temperature"] = opts["temp"]
        series.append({"time": _z(t), "data": data})
    doc = {"type": "Feature",
           "geometry": {"type": "Point", "coordinates": [11.0716, 60.7957, 130]},
           "properties": {"meta": {"updated_at": _z(base), "units": {"air_temperature": "celsius"}},
                          "timeseries": series}}
    if drop == "properties":
        del doc["properties"]
    elif drop == "timeseries":
        del doc["properties"]["timeseries"]
    elif drop == "series_items":
        doc["properties"]["timeseries"] = []
    return doc


def trips_doc(variables: dict, n: int = 3, late_min: int | None = None,
              late_count: int | None = None, end_before_start: bool = False,
              drop_key: str | None = None) -> dict:
    """A journey-planner answer built around the query's own dateTime.
    late_min: the first late_count patterns (default all) arrive that many
    minutes after the arrive-by time (or, for a return, leave that many
    minutes before the depart-after time)."""
    dt = datetime.fromisoformat(variables["dt"])
    arrive_by = variables["arriveBy"]
    trip = timedelta(minutes=40)
    pats = []
    for i in range(n):
        if late_min is not None and (late_count is None or i < late_count):
            off = timedelta(minutes=late_min)
            end = dt + off if arrive_by else dt - off + trip
        else:
            off = timedelta(minutes=5 + 15 * i)
            end = dt - off if arrive_by else dt + off + trip
        start = end - trip
        if end_before_start:
            start, end = end, start
        leg = {"mode": "bus", "distance": 9000.0, "expectedStartTime": start.isoformat(),
               "expectedEndTime": end.isoformat(), "fromPlace": {"name": "Hamar stasjon"},
               "toPlace": {"name": "Testgata"}, "line": {"publicCode": "1", "name": "Testlinje"}}
        p = {"expectedStartTime": start.isoformat(), "expectedEndTime": end.isoformat(),
             "duration": int((end - start).total_seconds()), "walkDistance": 120.0, "legs": [leg]}
        if drop_key:
            del p[drop_key]
        pats.append(p)
    return {"data": {"trip": {"tripPatterns": pats}}}


def places_doc(lat: float = 60.7957, lon: float = 11.0716, n: int = 1) -> dict:
    return {"features": [{"geometry": {"type": "Point", "coordinates": [lon, lat]},
                          "properties": {"id": f"stress:address:{i}", "label": "Testgata 1, Hamar"}}
                         for i in range(n)]}


DEFAULT_BODY = {"met": {"forecast": {}}, "journey": {"trips": {}}, "geocoder": {"places": {}}}


class FakeSession:
    """Stands in for requests.Session. Answers from the case's script: per
    endpoint a list of phases, each used until `until_s` seconds after the
    case started (the last one for ever); a phase with from_place applies only
    to trip requests whose "from" place is that id. A phase may raise (connection,
    timeout), wait (delay_s, simulated), or answer with a status, headers and
    a body. Every call is recorded."""

    def __init__(self, script: dict, clock: Clock, event_start: datetime):
        self.headers = {}
        self.script, self.clock, self.event_start = script, clock, event_start
        self.t0 = clock.t
        self.calls: list[str] = []

    def get(self, url, timeout=None, params=None, headers=None):
        return self._answer(url, timeout, None)

    def post(self, url, timeout=None, json=None):
        try:                               # as requests does before sending
            _json.dumps(json, allow_nan=False)
        except ValueError as e:
            raise requests.exceptions.InvalidJSONError(e) from e
        return self._answer(url, timeout, json)

    def _answer(self, url, timeout, payload):
        ep = ENDPOINTS[url]
        elapsed = self.clock.t - self.t0
        phases = self.script.get(ep) or [{}]
        place = (((payload or {}).get("variables") or {}).get("from") or {}).get("place")
        phase = next((p for p in phases if elapsed < p.get("until_s", float("inf"))
                      and p.get("from_place", place) == place), phases[-1])
        self.calls.append(ep)
        delay = float("inf") if phase.get("raise") == "timeout" else phase.get("delay_s", 0)
        if delay >= timeout:
            self.clock.wait(timeout)
            raise requests.ReadTimeout(f"simulated: no answer within {timeout} s")
        self.clock.wait(delay)
        if phase.get("raise") == "connection":
            raise requests.ConnectionError("simulated: connection refused")
        return self._response(url, ep, phase, payload)

    def _response(self, url, ep, phase, payload):
        body = phase.get("body", DEFAULT_BODY[ep])
        ctype = "application/json"
        if "text" in body:
            content, ctype = body["text"], body.get("content_type", "text/html")
        elif "json" in body:
            content = json.dumps(body["json"])
        elif "forecast" in body:
            content = json.dumps(forecast_doc(self.clock.t, self.event_start, **body["forecast"]))
        elif "trips" in body:
            content = json.dumps(trips_doc(payload["variables"], **body["trips"]))
        else:
            content = json.dumps(places_doc(**body["places"]))
        headers = {"Content-Type": ctype}
        exp = phase.get("expires", "+1800") if ep == "met" else None
        if isinstance(exp, str) and re.fullmatch(r"[+-]\d+", exp):
            exp = format_datetime(datetime.fromtimestamp(self.clock.t + int(exp), timezone.utc),
                                  usegmt=True)
        if exp is not None:
            headers["Expires"] = exp
        if "retry_after" in phase:
            headers["Retry-After"] = str(phase["retry_after"])
        r = requests.Response()
        r.status_code = phase.get("status", 200)
        r.reason = REASONS.get(r.status_code, "")
        r.url = url
        r._content = content.encode("utf-8")
        r.encoding = "utf-8"
        r.headers = requests.structures.CaseInsensitiveDict(headers)
        return r


# --- calling the real web and MCP code ----------------------------------------

def http_get(handler_cls, path: str) -> tuple[int, object]:
    """One GET through the real request handler, in-process (no socket)."""
    h = handler_cls.__new__(handler_cls)
    h.path, h.command, h.request_version = path, "GET", "HTTP/1.1"
    h.requestline = f"GET {urlparse(path).path} HTTP/1.1"
    h.headers, h.wfile = Message(), io.BytesIO()
    h.client_address, h.close_connection = ("127.0.0.1", 0), True
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        h.do_GET()
    head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body.decode("utf-8"))


def mcp_call(tools: BevegTools, name: str, args: dict) -> tuple[bool, str]:
    with contextlib.redirect_stderr(io.StringIO()):
        res = tools.call(name, args)
    return res["isError"], res["content"][0]["text"]


# --- the judge -----------------------------------------------------------------

def _names_service(msg: str) -> bool:
    m = msg.casefold()
    return any(w in m for w in SERVICE_WORDS)


def _in_norway(p) -> bool:
    try:
        return NORWAY[0] <= float(p["lat"]) <= NORWAY[1] and NORWAY[2] <= float(p["lon"]) <= NORWAY[3]
    except (KeyError, TypeError, ValueError):
        return False


def _num_ok(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and TEMP_RANGE[0] <= v <= TEMP_RANGE[1]


def _check_weather(b: dict, ctx: dict) -> tuple[list[str], str]:
    probs = []
    if not _in_norway(b.get("venue") or {}):
        probs.append(f"venue at {(b.get('venue') or {}).get('lat')},{(b.get('venue') or {}).get('lon')} "
                     "is outside Norway")
    if not b.get("available"):
        try:
            until = datetime.fromisoformat(b["forecast_until"])
            if until < ctx["now"]:
                probs.append(f"says the forecast is not out yet, but 'forecast until' {b['forecast_until']} "
                             "is in the past")
        except (KeyError, TypeError, ValueError):
            probs.append("available false without a usable forecast_until")
        return probs, "not_in_forecast"
    s = b.get("at_start") or {}
    if not _num_ok(s.get("temp")):
        probs.append(f"temperature at the start is {s.get('temp')!r}")
    try:
        t = datetime.fromisoformat(s["time"])
        if abs(t - ctx["start"]) > timedelta(hours=3):
            probs.append(f"forecast slot {s['time']} is {abs(t - ctx['start'])} away from the start")
    except (KeyError, TypeError, ValueError):
        probs.append("forecast slot without a usable time")
    for x in b.get("strip") or []:
        if x.get("temp") is not None and not _num_ok(x.get("temp")):
            probs.append(f"temperature {x.get('temp')!r} in the hour strip")
            break
    if b.get("stale"):
        age = b.get("stale_age_s")
        if not isinstance(age, (int, float)) or age > 6 * 3600:
            probs.append(f"stale forecast with age {age!r}")
        return probs, "stale"
    return probs, "ok_approx" if (b.get("venue") or {}).get("approximate") else "ok"


def _check_trips(b: dict, ctx: dict, direction: str) -> tuple[list[str], str]:
    probs = []
    if not _in_norway(b.get("venue") or {}):
        probs.append("venue outside Norway")
    trips = b.get("trips")
    if not isinstance(trips, list):
        return probs + ["trips is not a list"], "wrong_data"
    for i, p in enumerate(trips):
        try:
            s = datetime.fromisoformat(p["expectedStartTime"])
            e = datetime.fromisoformat(p["expectedEndTime"])
            if not isinstance(p["legs"], list):
                raise TypeError
        except (KeyError, TypeError, ValueError):
            probs.append(f"trip {i} has no usable start/end time or legs")
            continue
        if e < s:
            probs.append(f"trip {i} ends ({e:%H:%M}) before it starts ({s:%H:%M})")
        if direction == "out" and e > ctx["start"]:
            probs.append(f"trip {i} arrives {e:%H:%M}, after the event starts ({ctx['start']:%H:%M})")
        if direction == "return" and s < ctx["end"]:
            probs.append(f"trip {i} leaves {s:%H:%M}, before the event ends ({ctx['end']:%H:%M})")
    if not trips:
        return probs, "no_trips"
    return probs, "ok_approx" if (b.get("venue") or {}).get("approximate") else "ok"


def _check_places(b, ctx) -> tuple[list[str], str]:
    if not isinstance(b, list):
        return ["places is not a list"], "wrong_data"
    probs = [f"place {i} at {p.get('lat')},{p.get('lon')} is outside Norway"
             for i, p in enumerate(b) if not _in_norway(p)]
    return probs, "ok" if b else "no_places"


def classify(call: str, status: int, body, ctx: dict) -> tuple[str, str]:
    """(outcome, detail) for one answer, by our own checks."""
    if status == 400:
        return "bad_request", f"HTTP 400 {body.get('error')!r}"
    if status == 502:
        msg = body.get("error", "")
        return ("unavailable" if _names_service(msg) else "unclear_error"), f"HTTP 502 {msg!r}"
    if status == 404:                 # the event exists: a 404 blames the event
        return "unknown_event", f"HTTP 404 {body.get('error')!r}"
    if status != 200:
        return "crash", f"HTTP {status} {body.get('error') if isinstance(body, dict) else body!r}"
    if call == "weather":
        probs, outcome = _check_weather(body, ctx)
    elif call == "places":
        probs, outcome = _check_places(body, ctx)
    else:
        probs, outcome = _check_trips(body, ctx, "return" if call == "trips_return" else "out")
    if probs:
        return "wrong_data", "; ".join(probs)
    return outcome, _summary(call, body)


def classify_mcp(call: str, is_error: bool, text: str, ctx: dict) -> tuple[str, str]:
    if is_error:
        if "internal error" in text:
            return "crash", f"MCP error {text!r}"
        return ("unavailable" if _names_service(text) else "unclear_error"), f"MCP error {text!r}"
    return classify(call, 200, json.loads(text), ctx)


def _summary(call: str, b) -> str:
    if call == "places":
        return f"{len(b)} place(s)"
    if call == "weather":
        if not b.get("available"):
            return f"not in forecast (until {b.get('forecast_until')})"
        s = b["at_start"]
        extra = f", stale {b['stale_age_s']} s" if b.get("stale") else ""
        return f"{s['temp']} C at {s['time']}{extra}" + (", venue approximate"
                                                         if b["venue"].get("approximate") else "")
    rej = f", {b['rejected_trips']} rejected" if b.get("rejected_trips") else ""
    return f"{len(b['trips'])} trip(s){rej}" + (", venue approximate" if b["venue"].get("approximate") else "")


# --- running the cases -----------------------------------------------------------

def _context(event: dict, cfg: dict, clock: Clock) -> dict:
    start = datetime.fromisoformat(event["start"])
    end = datetime.fromisoformat(event["end"])
    return {"now": datetime.fromtimestamp(clock.t, timezone.utc), "start": start, "end": end}


def run_case(case: dict, cfg: dict, event: dict, clock: Clock, ref: float, repair: bool, via: str):
    """One fresh app (fresh caches and breakers) for one case and one way in."""
    clock.reset(ref)
    app_cls, entur_cls, yr_cls = ((App, services.Entur, services.Yr) if repair else
                                  (baseline.BaselineApp, baseline.BaselineEntur, baseline.BaselineYr))
    app = app_cls(cfg, show_unenriched=False)
    app.entur = entur_cls(cfg["entur"]["client_name"], cfg["focus"])
    app.yr = yr_cls()
    fake = FakeSession(case.get("script") or {}, clock, datetime.fromisoformat(event["start"]))
    app.entur.s = app.yr.s = fake

    def lookup(eid):
        if eid != event["id"]:
            raise LookupError(eid)
        return dict(event)

    app.event = lookup
    handler = make_handler(app)
    tools = BevegTools(cfg)
    tools.app = app
    origin = cfg["origins"][0]
    steps = []
    for st in case["steps"]:
        call = st.get("call", "weather")
        if via == "mcp" and (call == "places" or "origin" in st):
            continue          # no MCP tool for the bare place search or a raw lat/lon origin
        clock.t = max(clock.t, ref + st.get("at_s", 0))
        n0, w0, t_req = len(fake.calls), clock.waited, clock.t - ref
        if via == "http":
            if call == "weather":
                status, body = http_get(handler, f"/api/event/{event['id']}/weather")
            elif call == "places":
                status, body = http_get(handler, f"/api/places?q={quote(st.get('q', 'Testgata 1'))}")
            else:
                o = {**origin, **st.get("origin", {})}
                q = urlencode({"id": o["id"], "name": o["name"], "lat": o["lat"],
                               "lon": o["lon"], "dir": "return" if call == "trips_return" else "out"})
                status, body = http_get(handler, f"/api/event/{event['id']}/trips?{q}")
            outcome, detail = classify(call, status, body, _context(event, cfg, clock))
        else:
            if call == "weather":
                err, text = mcp_call(tools, "event_weather", {"event_id": event["id"]})
            else:
                err, text = mcp_call(tools, "event_trips", {
                    "event_id": event["id"], "origin": origin["name"],
                    "direction": "return" if call == "trips_return" else "out"})
            outcome, detail = classify_mcp(call, err, text, _context(event, cfg, clock))
        expect = st.get("expect", "ok")
        steps.append({"at_s": round(t_req), "call": call, "http_only": call == "places" or "origin" in st,
                      "expect": expect, "observed": outcome,
                      "detail": detail, "pass": outcome == expect,
                      "network_calls": fake.calls[n0:], "waited_s": round(clock.waited - w0, 1)})
    if not steps:
        return None
    calls = Counter(fake.calls)
    limit_fails = []
    for ep, lim in (case.get("calls") or {}).items():
        if "max" in lim and calls[ep] > lim["max"]:
            limit_fails.append(f"{calls[ep]} {ep} calls, at most {lim['max']} expected"
                               " (hammering the service)")
        if "min" in lim and calls[ep] < lim["min"] and len(steps) == len(case["steps"]):
            limit_fails.append(f"{calls[ep]} {ep} calls, at least {lim['min']} expected"
                               " (cache kept too long, or a service paused)")
    return {"pass": all(s["pass"] for s in steps) and not limit_fails, "steps": steps,
            "calls": dict(calls), "limit_fails": limit_fails, "waited_s": round(clock.waited, 1)}


def evaluate(repair: bool = True, now=None):
    """Run every case twice (HTTP, MCP); writes nothing. Returns (report, lines)."""
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cfg = yaml.safe_load(WEB_CONFIG.read_text(encoding="utf-8"))
    cfg["entur"]["enabled"] = cfg["yr"]["enabled"] = True
    cfg["venues"] = {}                                # the venue must go through the geocoder
    ref = (now or datetime.fromisoformat(doc["now"])).timestamp()
    clock = Clock()
    results = []
    with patched(clock):
        for case in doc["cases"]:
            event = doc["events"][case.get("event", "tomorrow")]
            runs = {via: run_case(case, cfg, event, clock, ref, repair, via) for via in ("http", "mcp")}
            ok = all(r["pass"] for r in runs.values() if r)
            verdict = "PASS" if ok else ("KNOWN_GAP" if case.get("known_limitation") else "FAIL")
            failed_as = sorted({s["observed"] for r in runs.values() if r for s in r["steps"]
                                if not s["pass"]} | ({"call_limit"} if any(
                                    r and r["limit_fails"] for r in runs.values()) else set()))
            results.append({"id": case["id"], "service": case["service"], "class": case["class"],
                            "perturbation": case["perturbation"],
                            "expect": [s.get("expect", "ok") for s in case["steps"]],
                            "verdict": verdict, "failed_as": failed_as, **runs})
    counts = {v: sum(r["verdict"] == v for r in results) for v in ("PASS", "FAIL", "KNOWN_GAP")}
    kinds = Counter(k for r in results if r["verdict"] != "PASS" for k in r["failed_as"])
    mode = "repair" if repair else "norepair"
    report = {"fixture": FIXTURE.as_posix(), "mode": mode, "now": datetime.fromtimestamp(
                  ref, timezone.utc).isoformat(), "repair": repair,
              "totals": {**counts, "cases": len(results), "failed_as": dict(sorted(kinds.items()))},
              "results": results}
    lines = [f"Dependency-failure stress test  mode={mode}  now={doc['now']}", ""]
    for r in results:
        lines.append(f"{r['verdict']:<9} {r['id']:<30} {r['class']:<11} "
                     f"expect={'/'.join(r['expect'])}")
        for via in ("http", "mcp"):
            run = r[via]
            if not run:
                continue
            obs = "/".join(s["observed"] for s in run["steps"])
            lines.append(f"{'':<10}{via:<5} observed={obs}  calls={run['calls']}  "
                         f"waited={run['waited_s']} s")
            for s in run["steps"]:
                if not s["pass"]:
                    lines.append(f"{'':<16}t={s['at_s']} s {s['call']}: {s['detail']}")
            for f in run["limit_fails"]:
                lines.append(f"{'':<16}{f}")
    t = report["totals"]
    lines += ["", f"{t['PASS']}/{t['cases']} PASS, {t['FAIL']} FAIL, {t['KNOWN_GAP']} known gap; "
              f"failed as {t['failed_as'] or 'nothing'}"]
    return report, lines


def run(repair: bool = True) -> int:
    report, lines = evaluate(repair)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mode = report["mode"]
    jpath, tpath = OUT_DIR / f"deps_{mode}.json", OUT_DIR / f"deps_{mode}.txt"
    moved = keep([jpath, tpath], run_stamp("stress_deps"))
    if moved:
        print(f"archived previous stress output to archive/{moved[0].parts[1]}")
    jpath.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"wrote {jpath.as_posix()} and {tpath.as_posix()}")
    return 1 if report["totals"]["FAIL"] else 0
