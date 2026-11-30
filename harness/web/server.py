"""Demo web page: pick an event and a date, see how to get there and the weather.

Stdlib http.server only. The public pages read the latest published list
from the database (out/events.db, see harness/db.py) and write nothing. The
only writes come from the admin API (harness/web/admin.py, behind a login):
overrides, the admin log and the dedupe+match re-run they trigger, all in the
database (copied into archive/ first). Event descriptions are not sent to the
browser, because they can name contact people (CLAUDE.md: no personal data).
"""
import json
import math
import sys
import threading
from http.cookies import CookieError, SimpleCookie
from datetime import datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from harness import db
from harness.places import towns
from harness.stages.match import to_aware
from harness.db import event_id  # noqa: F401  (re-exported: harness.web.server.event_id)
from harness.web.admin import COOKIE, MAX_BODY, Admin, error_response
from harness.web.services import Entur, ServiceError, Yr, in_norway

STATIC = Path(__file__).parent / "static"
NO_EVENTS = "No events yet: run `python run.py all --offline --mock` first."
# Venue addresses come from the probe fixtures (one per source).
FIXTURES = [Path("fixtures/hamar_kommune.json"), Path("fixtures/ticketmaster.json"),
            Path("fixtures/kulturradar.json")]
CONTENT_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css",
                 ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
                 ".webp": "image/webp"}


END_OF_DAY = {dtime(23, 59), dtime(23, 59, 59)}   # a date-only end, not a real end time


def listing(e: dict, now: datetime) -> tuple[datetime, datetime, bool] | None:
    """(start, end, time_known) if the event belongs on the list at `now`,
    else None. Never raises, so one bad event cannot break the whole list:
    an unparsable start/end (published unmatched, see the admin page) cannot
    be placed on a date and is left out; a time without an offset is Oslo
    wall time (match.to_aware). Midnight starts come from date-only listings:
    the time is unknown and the event lasts the day. Ended before now: out.
    (harness/evaluation.py uses this too, with its fixed reference now.)"""
    try:
        start = to_aware(datetime.fromisoformat(e["start"]))
        end = to_aware(datetime.fromisoformat(e["end"])) if e.get("end") else start
        time_known = start.timetz().replace(tzinfo=None) != dtime(0, 0)
        if not time_known:
            end = max(end, start + timedelta(days=1))
        if end < now:
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return start, end, time_known


def load_events(show_unenriched: bool = False) -> list[dict]:
    """Upcoming events from the latest published run in the database, soonest
    first. Read-only connection: never creates or changes anything (MCP too).

    Events the LLM did not enrich (no summaries or category) are not published,
    so they are left out; show_unenriched=True (config/web.yaml) adds them from
    the same run's input. The MCP server always uses the default (False).
    Suspected prompt injections (db.SUSPECT) are never added: their title or
    venue can be the attack text. App.event (weather/trips by id) reads this
    list, so those paths never see them either. The one exception is a
    suspect an admin approved after reviewing its source text: it is in the
    published list itself (no summaries, "review" set; harness.stages.pipeline).
    """
    try:
        conn = db.connect(readonly=True)
    except db.NoData:
        raise ServiceError(NO_EVENTS) from None
    try:
        run = db.latest_published_run(conn)
        if run is None:
            raise ServiceError(NO_EVENTS)
        # (public id, event): published events keep their usual id; a not-enriched
        # event uses its stored id, which carries the -2/-3 suffix if its link and
        # start repeat an enriched event's, so ids never collide.
        events = [(event_id(p["data"]), p["data"]) for p in db.published(conn, run["id"])]
        if show_unenriched:
            events += [(r["id"], r["data"]) for r in db.run_events(conn, run["id"])
                       if not db.is_enriched(r) and r.get("enrichment") != db.SUSPECT]
    finally:
        conn.close()
    addresses = {}
    for fixture in FIXTURES:
        if fixture.is_file():
            for item in json.loads(fixture.read_text(encoding="utf-8")):
                addresses[item["url"]] = item.get("address", "")

    now = datetime.now(timezone.utc)
    out = []
    for eid, e in events:
        when = listing(e, now)
        if when is None:
            continue
        time_known = when[2]
        out.append({
            "id": eid, "title": e["title"], "start": e["start"],
            "end": e.get("end"), "time_known": time_known, "venue": e["venue"],
            "address": addresses.get(e["source_url"], ""),
            "municipality": e.get("municipality", ""), "category": e.get("category", ""),
            "cancelled": e.get("cancelled", False), "summary_en": e.get("summary_en", ""),
            "summary_no": e.get("summary_no", ""), "summary_de": e.get("summary_de", ""),
            "source_url": e["source_url"],
            # Only source URLs (match stage), never names: safe to expose.
            "also_listed_at": e.get("also_listed_at") or [e["source_url"]],
            # {"approved": true, "at": ...} for a suspected prompt injection an
            # admin reviewed and published: no AI summaries (category "other").
            # null for every other event. Never names the admin.
            "review": e.get("review"),
        })
    return sorted(out, key=lambda e: e["start"])


class App:
    def __init__(self, cfg: dict, show_unenriched: bool | None = None):
        """show_unenriched: None = config/web.yaml's value (web page); the MCP
        server passes False, so its tools never see not-enriched events."""
        self.cfg = cfg
        self.show_unenriched = (bool(cfg.get("show_unenriched")) if show_unenriched is None
                                else show_unenriched)
        self.entur = Entur(cfg["entur"]["client_name"], cfg["focus"])
        self.yr = Yr()
        self._places: dict[str, dict] = {}
        self._lock = threading.Lock()
        # town -> kommune for /api/config, read once: a broken YAML must not take
        # down the config call (the page then works without town search).
        try:
            self.towns = towns()
        except Exception as e:                       # yaml.YAMLError, OSError, ...
            print(f"warning: config/municipalities.yaml unreadable ({type(e).__name__}); "
                  "serving towns = {}", file=sys.stderr)
            self.towns = {}

    def event(self, eid: str) -> dict:
        for e in load_events(self.show_unenriched):
            if e["id"] == eid:
                return e
        raise LookupError(eid)

    def venue_place(self, e: dict) -> dict:
        """Coordinates for the venue: manual fix, then Entur geocoder, then town centre."""
        manual = (self.cfg.get("venues") or {}).get(e["venue"])
        if manual:
            return {"name": e["venue"], "lat": manual[0], "lon": manual[1], "approximate": False}
        # Full addresses geocode well as they are; a bare venue name ("Teatersalen")
        # needs the town, or the geocoder may pick a namesake elsewhere in Norway.
        text = e["address"] or f"{e['venue']}, {e['municipality']}"
        with self._lock:
            if text in self._places:
                return self._places[text]
        try:
            hits = self.entur.places(text, size=1)
        except ServiceError:
            # Geocoder down or garbage: the town centre for this answer only.
            # Not remembered, or the venue would stay approximate after Entur
            # recovers (docs/stress-deps.md, geo_recovery_sticky).
            return {"name": e["venue"], **self.cfg["focus"], "approximate": True}
        if hits:
            place = {"name": e["venue"], "lat": hits[0]["lat"], "lon": hits[0]["lon"],
                     "approximate": False}
        else:
            place = {"name": e["venue"], **self.cfg["focus"], "approximate": True}
        with self._lock:
            self._places[text] = place
        return place

    @staticmethod
    def same_tz(a: datetime, b: datetime) -> datetime:
        """b in a's terms. If only one is naive, it takes the other's offset: both
        are local Oslo times from the same listing (no tzdata on Windows)."""
        if (a.tzinfo is None) == (b.tzinfo is None):
            return b.astimezone(a.tzinfo) if a.tzinfo else b
        return b.replace(tzinfo=a.tzinfo)

    @staticmethod
    def when(e: dict, default_hour: int) -> tuple[datetime, datetime]:
        start = datetime.fromisoformat(e["start"])
        end = App.same_tz(start, datetime.fromisoformat(e["end"])) if e["end"] else start
        if not e["time_known"]:
            start = start.replace(hour=default_hour)
            end = start
        return start, max(start, end)

    def trips(self, eid: str, origin: dict, direction: str = "out") -> dict:
        """direction "out": origin -> venue, arriving before the start.
        "return": venue -> origin, departing after the end. The end is guessed as
        start + 2 h when it or the time is unknown, or when the event runs over
        several days (then the return is planned on the first day)."""
        if direction not in ("out", "return"):
            raise ValueError(f"bad direction: {direction!r}")
        if not self.cfg["entur"]["enabled"]:
            raise ServiceError("Travel info is switched off (config/web.yaml).")
        # A bad origin is the user's fault (ValueError -> 400) and is never sent
        # on: a NaN would fail inside requests, and a point abroad would only
        # get an error back from Entur.
        lat, lon = origin.get("lat"), origin.get("lon")
        if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                and math.isfinite(lat) and math.isfinite(lon) and in_norway(lat, lon)):
            raise ValueError("the starting point must be a place in Norway")
        ent = self.cfg["entur"]
        e = self.event(eid)
        start, _ = self.when(e, 10)
        dest = self.venue_place(e)
        # Trips Entur sent that fail the checks in services.check_trips (arrive
        # after the start, leave before the end, end before they start): left
        # out, counted.
        rejected = []

        def flagged(out: dict) -> dict:
            if rejected:
                out["rejected_trips"] = len(rejected)
            return out

        if direction == "out":
            arrive = start - timedelta(minutes=ent["arrive_minutes_before"])
            patterns = self.entur.trips(origin, dest, arrive, ent["trips"], rejected=rejected,
                                        deadline=start)
            return flagged({"direction": "out", "arrive_by": arrive.isoformat(),
                            "time_guessed": not e["time_known"], "venue": dest,
                            "trips": patterns})
        end = self.same_tz(start, datetime.fromisoformat(e["end"])) if e["end"] else None
        # 23:59 / 23:59:59 is how a date-only end is written (sources.base.
        # normalise_iso, Ticketmaster's end_of_day, Hamar's own date-only
        # listings): the end time is unknown, so the 2-hour guess applies.
        end_known = (e["time_known"] and end is not None and end.date() == start.date()
                     and end.timetz().replace(tzinfo=None, microsecond=0) not in END_OF_DAY)
        if not end_known:
            end = start + timedelta(hours=2)
        depart = max(end, start) + timedelta(minutes=ent.get("return_minutes_after", 10))
        patterns = self.entur.trips(dest, origin, depart, ent["trips"], arrive_by=False,
                                    rejected=rejected, deadline=max(end, start))
        return flagged({"direction": "return", "depart_after": depart.isoformat(),
                        "time_guessed": not end_known, "venue": dest, "trips": patterns})

    def dependency_state(self) -> list[dict]:
        """Read-only circuit-breaker state per outside endpoint (admin summary)."""
        return [self.entur.geo_breaker.state(), self.entur.trip_breaker.state(),
                self.yr.breaker.state()]

    def weather(self, eid: str) -> dict:
        if not self.cfg["yr"]["enabled"]:
            raise ServiceError("Weather is switched off (config/web.yaml).")
        e = self.event(eid)
        start, end = self.when(e, 12)
        place = self.venue_place(e)
        return {"venue": place, "time_guessed": not e["time_known"],
                **self.yr.at(place["lat"], place["lon"], start, end)}


class BodyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def make_handler(app: App, admin: Admin | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # Log the path only: query strings can hold a typed starting point.
            print(f"{self.command} {urlparse(self.path).path} -> {args[1] if len(args) > 1 else ''}")

        def send(self, status: int, body: bytes, ctype: str, cookie: str | None = None):
            self.send_response(status)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def json(self, data, status: int = 200, cookie: str | None = None):
            self.send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                      "application/json", cookie)

        def session_token(self) -> str | None:
            try:
                morsel = SimpleCookie(self.headers.get("Cookie") or "").get(COOKIE)
            except CookieError:
                return None
            return morsel.value if morsel else None

        def read_json(self) -> dict:
            """POST body: at most MAX_BODY bytes of a JSON object ({} if empty)."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise BodyError(400, "bad Content-Length") from None
            if length > MAX_BODY or length < 0:
                self.close_connection = True       # the body is left unread
                raise BodyError(413, "request body too large")
            raw = self.rfile.read(length) if length else b""
            if not raw.strip():
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise BodyError(400, "invalid JSON") from None
            if not isinstance(data, dict):
                raise BodyError(400, "JSON body must be an object")
            return data

        def admin_api(self, method: str, parts: list[str], q: dict):
            if admin is None:
                return self.json({"error": "not found"}, 404)
            try:
                body = self.read_json() if method == "POST" else None
            except BodyError as e:
                return self.json({"error": e.message}, e.status)
            try:   # Admin.handle answers every error itself; this is a last guard
                status, data, cookie = admin.handle(method, parts[2:], q, body,
                                                    self.session_token())
            except Exception as e:
                (status, data), cookie = error_response(e), None
            self.json(data, status, cookie)

        def do_POST(self):
            self.route("POST")

        def do_DELETE(self):
            self.route("DELETE")

        def route(self, method: str):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            parts = [p for p in url.path.split("/") if p]
            if parts[:2] == ["api", "admin"]:
                try:
                    return self.admin_api(method, parts, q)
                except Exception as e:
                    status, data = error_response(e)
                    return self.json(data, status)
            self.close_connection = True           # any body is left unread
            self.json({"error": "not found"}, 404)

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            parts = [p for p in url.path.split("/") if p]
            try:
                if parts[:2] == ["api", "admin"]:
                    return self.admin_api("GET", parts, q)
                if not parts or parts == ["index.html"]:
                    return self.static("index.html")
                if parts == ["admin"]:
                    return self.static("admin.html")
                if parts[0] == "static" and len(parts) == 2:
                    return self.static(parts[1])
                if parts == ["api", "config"]:
                    return self.json({"origins": app.cfg["origins"],
                                      "entur": app.cfg["entur"]["enabled"],
                                      "yr": app.cfg["yr"]["enabled"],
                                      # town -> kommune (config/municipalities.yaml):
                                      # search "Moelv" finds municipality "Ringsaker"
                                      "towns": app.towns})
                if parts == ["api", "events"]:
                    return self.json(load_events(app.show_unenriched))
                if parts == ["api", "places"]:
                    return self.json(app.entur.places(q.get("q", "")) if q.get("q") else [])
                if len(parts) == 4 and parts[:2] == ["api", "event"]:
                    if parts[3] == "weather":
                        return self.json(app.weather(parts[2]))
                    if parts[3] == "trips":
                        origin = {"id": q.get("id", ""), "name": q.get("name", "Start"),
                                  "lat": float(q["lat"]), "lon": float(q["lon"])}
                        return self.json(app.trips(parts[2], origin, q.get("dir", "out")))
                self.json({"error": "not found"}, 404)
            except (KeyError, ValueError):  # before LookupError: KeyError is one
                self.json({"error": "bad request"}, 400)
            except LookupError:
                self.json({"error": "unknown event"}, 404)
            except ServiceError as e:
                self.json({"error": str(e)}, 502)
            except Exception as e:     # e.g. database locked: always answer
                status, data = error_response(e)
                self.json(data, status)

        def static(self, name: str):
            path = (STATIC / name).resolve()
            if path.parent != STATIC.resolve() or not path.is_file():
                return self.json({"error": "not found"}, 404)
            ctype = CONTENT_TYPES.get(path.suffix, "application/octet-stream")
            self.send(200, path.read_bytes(), ctype)

    return Handler


def serve(config_path: str, host: str, port: int,
          pipeline_config: str = "config/pipeline.yaml"):
    cfg = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    pcfg = yaml.safe_load(Path(pipeline_config).read_text(encoding="utf-8")) or {}
    # The admin re-run must match like `python run.py match` does.
    admin = Admin(cfg.get("admin"), pcfg.get("match") or {})
    app = App(cfg)
    admin.dependencies = app.dependency_state      # breaker state in /api/admin/summary
    server = ThreadingHTTPServer((host, port), make_handler(app, admin))
    print(f"Serving on http://{host}:{port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            admin.flush_failed_logins(force=True)   # keep the last failed-login count
        except Exception as e:
            print(f"admin: could not write the failed-login count ({type(e).__name__})")
