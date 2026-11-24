import json
import re
import sys
from datetime import datetime, timezone

import requests

from harness.models import CATEGORIES, Event, RawItem

CANCELLED = re.compile(r"\b(avlyst|avlyses|cancelled|canceled)\b", re.I)

SYSTEM = f"""You help people in Innlandet, Norway, and visitors find local events (Norwegian and English).
You get one event as text. Reply with ONLY a JSON object with exactly these four keys:
- "category": one of {CATEGORIES}
- "summary_en": ONE English sentence, max 25 words
- "summary_no": the same sentence in Norwegian (bokmål), max 25 words
- "summary_de": the same sentence in German, max 25 words
Rules: use only facts from the text. Do not invent dates, times, prices or names.
Do not copy the description. Do not include URLs.
Do not include phone numbers or email addresses.
Example reply:
{{"category": "concert", "summary_en": "A live concert at the venue.", "summary_no": "En konsert på stedet.", "summary_de": "Ein Live-Konzert am Veranstaltungsort."}}"""

def build_messages(item: RawItem) -> list[dict]:
    user = (
        f"Title: {item.title}\nVenue: {item.venue}\nAddress: {item.address}\n"
        f"Start: {item.start}\nDescription: {item.description[:1200]}"
    )
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def parse_reply(text: str) -> dict:
    """Validate the model reply. Raises ValueError if it is unusable."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        d = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"not JSON: {e}") from None
    if not isinstance(d, dict):
        raise ValueError("JSON is not an object")
    if d.get("category") not in CATEGORIES:
        raise ValueError(f"bad category: {d.get('category')!r}")
    for k in ("summary_en", "summary_no", "summary_de"):
        if not isinstance(d.get(k), str) or not d[k].strip():
            raise ValueError(f"missing {k}")
        if len(d[k].split()) > 45:
            raise ValueError(f"{k} too long ({len(d[k].split())} words)")
        if "http" in d[k] or "www." in d[k]:
            raise ValueError(f"URL in {k}")
    return d


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def is_past(item: RawItem, now: datetime) -> bool:
    """Ended (or, without an end, started) before now. A missing or unparsable
    start counts as NOT past: the event is kept (and enriched like any other)
    so one bad date cannot crash the run; dedupe/match pass it through as
    skipped and run.py keeps it out of the exports eval/ reads."""
    start = _parse(item.start)
    if start is None:
        return False
    end = _parse(item.end) if item.end else None
    return (end or start) < now


def _event(item: RawItem, reply: dict | None = None) -> Event:
    """Event from a raw item; without an LLM reply it has no category or
    summaries (category "", summaries ""), everything else as usual."""
    return Event(
        title=item.title, start=item.start, end=item.end, venue=item.venue,
        source_id=item.source_id, source_url=item.url, language=item.language,
        original_url=item.original_url,
        description=item.description,
        # Hamar default only for the Hamar source; others keep their own city.
        municipality=item.municipality or (
            Event.municipality if item.source_id == "hamar_kommune" else ""),
        cancelled=bool(CANCELLED.search(item.title)),
        category=reply["category"] if reply else "",
        summary_en=reply["summary_en"].strip() if reply else "",
        summary_no=reply["summary_no"].strip() if reply else "",
        summary_de=reply["summary_de"].strip() if reply else "",
    )


def enrich(items, client, model, temperature, budget, limit=None, now=None,
           not_enriched: list | None = None):
    """`limit` caps the enriched events PER source_id, so one source cannot use
    it all. When the Budget stops, the upcoming items that were not reached
    are counted per source_id in stats["not_enriched_budget"].

    `not_enriched`, if given, receives (Event, reason) for every upcoming item
    that was not enriched, reason "budget" (not reached when the Budget
    stopped), "failed" (two bad replies) or "limit" (over --limit). Those
    Events have no category or summaries. Nothing extra is asked of the model:
    no additional Budget use. Past items are only counted (stats["past"]).
    """
    now = now or datetime.now(timezone.utc)
    events, stats = [], {"past": 0, "failed": 0, "not_enriched_budget": {}}
    per_source: dict[str, int] = {}
    limited = False
    rest = not_enriched if not_enriched is not None else []

    def count_rest(items_left):
        left = stats["not_enriched_budget"]
        for it in items_left:
            if not is_past(it, now):
                left[it.source_id] = left.get(it.source_id, 0) + 1
                rest.append((_event(it), "budget"))

    for idx, item in enumerate(items):
        if limit is not None and per_source.get(item.source_id, 0) >= limit:
            limited = True
            if not is_past(item, now):
                rest.append((_event(item), "limit"))
            continue
        if is_past(item, now):
            stats["past"] += 1
            continue
        name = item.url.rsplit("/", 1)[1]
        if _parse(item.start) is None:
            print(f"warn: unparsable start {item.start!r} for {name}; kept (not past)",
                  file=sys.stderr)
        reply = None
        for attempt in range(2):                      # one retry
            if budget.exhausted():
                break
            try:
                resp = client.chat(model, build_messages(item), temperature, json_mode=True)
            except (requests.exceptions.Timeout, requests.exceptions.HTTPError) as e:
                budget.record(turns=1)                # a failed call still costs a turn
                print(f"warn: {type(e).__name__} (attempt {attempt + 1}) for {name}")
                continue
            budget.record(turns=1, tokens=resp.tokens)
            try:
                reply = parse_reply(resp.text)
                break
            except ValueError as e:
                print(f"warn: attempt {attempt + 1} failed for {name}: {e}")
        if budget.stop_reason in ("max_turns", "max_tokens", "max_seconds") and reply is None:
            count_rest(items[idx:])           # this item and all later ones
            break
        if reply is None:
            stats["failed"] += 1
            rest.append((_event(item), "failed"))
            continue
        per_source[item.source_id] = per_source.get(item.source_id, 0) + 1
        events.append(_event(item, reply))
    if budget.stop_reason is None:
        budget.stop("limit" if limited else "all_items_done")
    return events, stats
