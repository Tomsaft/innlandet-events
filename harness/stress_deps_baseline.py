"""The unrepaired code, for `python run.py stress --deps --no-repair` only.

Verbatim copies of the method bodies of harness/web/services.py (Entur.places,
Entur.trips, Yr._forecast, Yr.at) and harness/web/server.py (App.venue_place,
App.trips) as committed in c0c90fe, before the dependency-failure repair. Only
the class names differ. checks/check_stress_deps.py proves that these copies
reproduce the run against the original files (docs/stress/deps_original_code_4.json),
case by case. Never used by the web page or the MCP server.
"""
import os
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

from harness.web.server import App
from harness.web.services import FORECAST, GEOCODER, JOURNEY, TRIP_QUERY, Entur, ServiceError, Yr


class BaselineEntur(Entur):
    def places(self, text: str, size: int = 6) -> list[dict]:
        try:
            r = self.s.get(GEOCODER, timeout=10, params={
                "text": text, "size": size, "lang": "no",
                "focus.point.lat": self.focus["lat"],
                "focus.point.lon": self.focus["lon"]})
            r.raise_for_status()
        except requests.RequestException as e:
            raise ServiceError(f"Entur geocoder: {e}") from e
        out = []
        for f in r.json().get("features", []):
            lon, lat = f["geometry"]["coordinates"]
            out.append({"id": f["properties"]["id"], "name": f["properties"]["label"],
                        "lat": lat, "lon": lon})
        return out

    def trips(self, origin: dict, dest: dict, when: datetime, n: int,
              arrive_by: bool = True) -> list[dict]:
        def location(p):
            loc = {"name": p["name"]}
            if str(p.get("id", "")).startswith("NSR:"):
                loc["place"] = p["id"]
            else:
                loc["coordinates"] = {"latitude": p["lat"], "longitude": p["lon"]}
            return loc

        variables = {"from": location(origin), "to": location(dest),
                     "dt": when.isoformat(), "n": n, "arriveBy": arrive_by}
        try:
            r = self.s.post(JOURNEY, timeout=20,
                            json={"query": TRIP_QUERY, "variables": variables})
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            raise ServiceError(f"Entur journey planner: {e}") from e
        if data.get("errors"):
            raise ServiceError(f"Entur journey planner: {data['errors'][0].get('message')}")
        return data["data"]["trip"]["tripPatterns"]


class BaselineYr(Yr):
    def _forecast(self, lat: float, lon: float) -> dict:
        contact = os.environ.get("CRAWLER_CONTACT")
        if not contact:
            raise ServiceError("Weather is off: set CRAWLER_CONTACT before "
                               "`python run.py serve` (MET Norway requires contact info).")
        # MET terms: at most 4 decimals in coordinates.
        key = (round(lat, 4), round(lon, 4))
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        try:
            r = self.s.get(FORECAST, timeout=10, params={"lat": key[0], "lon": key[1]},
                           headers={"User-Agent": "innlandet-events-student-project "
                                    f"(KIUA2003, University of Inland Norway; contact: {contact})"})
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            raise ServiceError(f"MET Norway: {e}") from e
        try:
            expires = parsedate_to_datetime(r.headers["Expires"]).timestamp()
        except (KeyError, TypeError, ValueError):
            expires = time.time() + 600
        with self._lock:
            self._cache[key] = (expires, data)
        return data

    def at(self, lat: float, lon: float, start: datetime, end: datetime) -> dict:
        series = self._forecast(lat, lon)["properties"]["timeseries"]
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
        confidence = "high" if days <= 2 else "medium" if days <= 5 else "low"
        return {"available": True, "days_until": days, "confidence": confidence,
                "at_start": nearest, "strip": strip or [nearest]}


class BaselineApp(App):
    def venue_place(self, e: dict) -> dict:
        manual = (self.cfg.get("venues") or {}).get(e["venue"])
        if manual:
            return {"name": e["venue"], "lat": manual[0], "lon": manual[1], "approximate": False}
        text = e["address"] or f"{e['venue']}, {e['municipality']}"
        with self._lock:
            if text in self._places:
                return self._places[text]
        try:
            hits = self.entur.places(text, size=1)
        except ServiceError:
            hits = []
        if hits:
            place = {"name": e["venue"], "lat": hits[0]["lat"], "lon": hits[0]["lon"],
                     "approximate": False}
        else:
            place = {"name": e["venue"], **self.cfg["focus"], "approximate": True}
        with self._lock:
            self._places[text] = place
        return place

    def trips(self, eid: str, origin: dict, direction: str = "out") -> dict:
        if direction not in ("out", "return"):
            raise ValueError(f"bad direction: {direction!r}")
        if not self.cfg["entur"]["enabled"]:
            raise ServiceError("Travel info is switched off (config/web.yaml).")
        ent = self.cfg["entur"]
        e = self.event(eid)
        start, _ = self.when(e, 10)
        dest = self.venue_place(e)
        if direction == "out":
            arrive = start - timedelta(minutes=ent["arrive_minutes_before"])
            patterns = self.entur.trips(origin, dest, arrive, ent["trips"])
            return {"direction": "out", "arrive_by": arrive.isoformat(),
                    "time_guessed": not e["time_known"], "venue": dest, "trips": patterns}
        end = self.same_tz(start, datetime.fromisoformat(e["end"])) if e["end"] else None
        end_known = e["time_known"] and end is not None and end.date() == start.date()
        if not end_known:
            end = start + timedelta(hours=2)
        depart = max(end, start) + timedelta(minutes=ent.get("return_minutes_after", 10))
        patterns = self.entur.trips(dest, origin, depart, ent["trips"], arrive_by=False)
        return {"direction": "return", "depart_after": depart.isoformat(),
                "time_guessed": not end_known, "venue": dest, "trips": patterns}
