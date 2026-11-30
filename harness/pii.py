import re

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Norwegian phone numbers: 8 digits, optional +47/0047, or a bare 47 right in
# front of the 8 digits ("47 91 23 45 67", "4791234567"; also glued to a word:
# "tlf+4791234567"), written as one block, 2-2-2-2 or 3-2-3 with a space or
# hyphen between groups, or with dots only ("91.23.45.67", "912.34.567"). Only
# the number (with its prefix) is replaced: the text around it is kept
# ("tlf 012 34 567 eller" -> "tlf [telefon fjernet] eller").
# Not phone numbers (lookarounds): ISO dates, also a number that would start
# inside one ("2026-12-04 2026-12-05"); two year-like groups 19xx/20xx joined by
# "-", "–" or a space ("Sesong 2026-2027"); a 4-digit time range ("kl 1800-2000").
# Privacy first: these are the only exceptions. Known, accepted over-matches
# (fail safe, the text is redacted): "10 11 12 13 desember", "Uke 48 49 50 51",
# "10-12 13-15". A real number written exactly like "2025 2026" or "1800-2000"
# is not redacted (none seen in the data).
_YEARS = r"(?:19|20)\d{2}[ \-–](?:19|20)\d{2}(?!\d)"
_TIMES = r"(?:[01]\d|2[0-3])[0-5]\d[ \-–](?:[01]\d|2[0-3])[0-5]\d(?!\d)"
_NOT_DATE = (r"(?!\d{4}-\d{2}-\d{2})"
             r"(?<!(?:19|20)\d{2}-)(?<!(?:19|20)\d{2}-\d{2}-)")   # not inside an ISO date
PHONE = re.compile(
    r"(?:(?<!\d)(?:\+47|0047|47(?=[ \-]?\d{2}[ \-.]?\d))[ \-.]?|(?<![\d+]))"
    + _NOT_DATE + r"(?!" + _YEARS + r")(?!" + _TIMES + r")"
    r"(?:\d{2}(?:[ \-]?\d{2}){3}|\d{3}[ \-]?\d{2}[ \-]?\d{3}"
    r"|\d{2}(?:\.\d{2}){3}|\d{3}\.\d{2}\.\d{3})(?!\d)"
)


def redact(text: str) -> str:
    text = EMAIL.sub("[epost fjernet]", text)
    text = PHONE.sub("[telefon fjernet]", text)
    return text
