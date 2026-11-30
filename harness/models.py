from dataclasses import dataclass, field

CATEGORIES = ["concert", "theatre", "talk", "exhibition", "sports", "kids",
              "senior", "course", "market", "food_drink", "religious",
              "meeting", "workshop", "other"]

@dataclass
class RawItem:
    """Fields extracted from a source page, before the LLM touches it."""
    source_id: str
    url: str
    fetched_at: str
    title: str
    start: str = ""             # ISO 8601 with offset, from JSON-LD; "" = missing
    end: str | None = None
    venue: str = ""
    address: str = ""
    description: str = ""       # emails/phones redacted
    schedule: list[str] = field(default_factory=list)
    language: str = "no"
    municipality: str = ""      # town/city if the source gives one; "" = Hamar default
    original_url: str = ""      # the listing's own source/ticket link (aggregators); "" = none


@dataclass
class Event:
    """Normalised event. Deliberately has NO personal-data fields."""
    title: str
    start: str
    venue: str
    source_id: str
    source_url: str
    language: str
    end: str | None = None
    category: str = "other"
    description: str = ""
    municipality: str = "Hamar"
    cancelled: bool = False
    summary_en: str = ""
    summary_no: str = ""
    summary_de: str = ""
    tags: list[str] = field(default_factory=list)
    original_url: str = ""      # source/ticket link from an aggregator; used by match, not served
    # harness.places rule that gave `municipality` ("postcode", ..., "default");
    # match prefers a merged copy's value over a "default" one. Internal: not
    # served, and left out of the out/*.json exports (run.py).
    municipality_rule: str = ""