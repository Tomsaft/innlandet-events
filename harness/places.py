"""Municipality (kommune) of an event, from its address, venue or source town.

The `municipality` field of an Event means the kommune for every source (the web
page labels it "Kommune"). Rules, in order (config/municipalities.yaml):

  postcode       a 4-digit postcode in the address that the map knows
  address_place  a known place name in a comma-separated part of the address
  source_town    the source's own town (Kulturradar/Ticketmaster), mapped
                 ("Moelv" -> Ringsaker, "Otta" -> Sel); a kommune maps to itself
  unmapped       the source's town is not in the map (e.g. "Hadeland", a
                 region): kept as given
  venue_place    known place names in the venue that all point to one kommune
  default        the source's default ("Hamar" for hamar_kommune)
  none           nothing at all: ""

Pure code, stdlib + PyYAML; no geocoding, no network.
"""
import re
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG = Path("config/municipalities.yaml")
_POSTCODE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def _fold(s: str | None) -> str:
    return " ".join((s or "").casefold().replace("-", " ").split())


@lru_cache(maxsize=4)
def maps(path: str = str(CONFIG)) -> tuple[dict, dict, dict]:
    d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    postcodes = {str(k): v for k, v in (d.get("postcodes") or {}).items()}
    places = {_fold(k): v for k, v in (d.get("places") or {}).items()}
    for v in list(places.values()) + list(postcodes.values()):
        places.setdefault(_fold(v), v)
    return postcodes, places, d.get("default") or {}


def _place_in(text: str, places: dict) -> str | None:
    """The one kommune the place names in the text point to; None if there is
    none, or more than one ("Stange Kirke og Hamar Domkirke": no guess)."""
    t = _fold(text)
    found = set()
    for name in sorted(places, key=len, reverse=True):     # "østre toten" before "toten"
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", t):
            found.add(places[name])
            t = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " ", t)
    return found.pop() if len(found) == 1 else None


def resolve(item) -> tuple[str, str]:
    """(kommune, rule) for a RawItem (or anything with source_id, address,
    venue, municipality)."""
    postcodes, places, default = maps()
    address = item.address or ""
    for m in _POSTCODE.finditer(address):
        if m.group(1) in postcodes:
            return postcodes[m.group(1)], "postcode"
    for part in reversed(address.split(",")):
        k = places.get(_fold(re.sub(r"\d", " ", part)))
        if k:
            return k, "address_place"
    if item.municipality:
        k = places.get(_fold(item.municipality))
        return (k, "source_town") if k else (item.municipality, "unmapped")
    k = _place_in(item.venue or "", places)
    if k:
        return k, "venue_place"
    if item.source_id in default:
        return default[item.source_id], "default"
    return "", "none"


def venue_hint(item) -> str | None:
    """The kommune a place name in the venue points to (for spot checks: a
    postcode that disagrees with the venue is worth a look)."""
    return _place_in(item.venue or "", maps()[1])


def towns(path: str = str(CONFIG)) -> dict[str, str]:
    """{lowercase place name: kommune} from the `places` section of the config
    (no postcodes), for /api/config: the front end maps a searched town such as
    "moelv" to the kommune stored in `municipality` ("Ringsaker")."""
    d = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    places = d.get("places") or {}
    out = {str(k).casefold(): v for k, v in places.items()}
    # Every kommune a value can be ("Sel", "Nord-Aurdal" ...) also maps to itself,
    # so a user can search for what the page shows.
    for v in list(places.values()) + list((d.get("postcodes") or {}).values()):
        out.setdefault(str(v).casefold(), v)
    return out
