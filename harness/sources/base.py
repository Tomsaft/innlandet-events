from abc import ABC, abstractmethod
import json
import re
from dataclasses import replace
from datetime import datetime, time as dtime
from pathlib import Path
from harness.models import RawItem
from harness.stages.match import to_aware

FIXTURE_DIR = Path("fixtures")
_DATE_ONLY = re.compile(r"^\d{4}-?\d{2}-?\d{2}$")      # 2026-12-27, also basic 20261227


def normalise_iso(value: str | None, end_of_day: bool = False) -> str | None:
    """A source date/time as ISO 8601 with an offset.

    Already with an offset (the usual case): returned unchanged, so the
    source's own offset is kept. Without an offset ("2026-12-27T17:00:00") it
    is Oslo wall time and gets +01:00 or +02:00 by the EU summer-time rule
    (match.to_aware: CEST from the last Sunday of March to the last Sunday of
    October, 01:00 UTC; no tzdata needed, which Windows lacks). In the hour
    that repeats when summer time ends (02:00-02:59 on the last Sunday of
    October) the later instance, +01:00, is taken; a wall time in the skipped
    spring hour gets +01:00. Date only ("2026-12-27", also the basic form
    "20261227"): midnight, or 23:59:59 for an end, like the sources' date-only
    listings (the web server reads 23:59:59 as "end time unknown"). Anything unparsable is returned unchanged: enrich keeps
    such an event and the web page leaves it out."""
    if value is None or not isinstance(value, str):
        return value
    v = value.strip()
    try:
        if _DATE_ONLY.match(v):
            day = datetime.fromisoformat(v).date()
            return to_aware(datetime.combine(day, dtime(23, 59, 59) if end_of_day
                                             else dtime(0, 0))).isoformat()
        dt = datetime.fromisoformat(v)
    except ValueError:
        return value
    return value if dt.tzinfo is not None else to_aware(dt).isoformat()


def normalise_dates(item: RawItem) -> RawItem:
    """The item with start and end through normalise_iso (sources call this)."""
    return replace(item, start=normalise_iso(item.start) or "",
                   end=normalise_iso(item.end, end_of_day=True))


class EventSource(ABC):
    """One adapter per calendar. Add Innlandet towns by adding subclasses."""
    id: str = "unnamed"

    @abstractmethod
    def fetch_live(self) -> list[RawItem]:
        """Fetch from the real source. Must respect robots.txt and terms."""

    def fetch(self, offline: bool = False) -> list[RawItem]:
        path = FIXTURE_DIR / f"{self.id}.json"
        if offline:
            data = json.loads(path.read_text(encoding="utf-8"))
            # Fixtures written before normalise_dates existed: same rule offline.
            return [normalise_dates(RawItem(**d)) for d in data]
        items = self.fetch_live()
        FIXTURE_DIR.mkdir(exist_ok=True)
        path.write_text(
            json.dumps([i.__dict__ for i in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return items


class Enricher(ABC):
    """Later: Yr weather and Entur transport attach extra info to events."""
    id: str = "unnamed"

    @abstractmethod
    def enrich(self, events: list) -> list:
        ...