"""Deterministic PII validators and span replacement (P02-T04, COND-PRIV-02).

These run on **every** redaction alongside the managed Azure AI Language service, and again as a *residual scan*
over the redacted output. They catch structured identifiers whose shape or checksum can be proven locally:
card numbers (Luhn), IBANs (mod-97), SSNs, phone numbers, e-mail addresses, IP addresses, dates of birth (with
context), street addresses, contextual account/routing numbers, long digit runs and spoken digit runs.

What they are **not**: a person-name or organisation detector. Names are found only by the managed service (plus
a tiny "my name is ..." heuristic), so regex-only mode (explicit local-development fallback) is clearly weaker and is
always labelled as such. Cross-chunk spans that the managed service cannot see (it receives bounded chunks) are
covered here only for the structured categories above.

Safety properties pinned by tests: patterns are linear-time on adversarial input (bounded quantifiers, anchored
run starts), replacement tokens contain no digits so they can never re-match, and no function logs or returns the
text it scans.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple

# Category key -> replacement token. Tokens contain no digits, so the residual scan can never re-match them.
TOKENS: Dict[str, str] = {
    "SSN": "***-**-****",
    "CARD": "****-****-****-****",
    "ACCOUNT": "ACCT-****",
    "ROUTING": "[ROUTING REDACTED]",
    "IBAN": "[IBAN REDACTED]",
    "ID": "[ID REDACTED]",
    "PHONE": "***-***-****",
    "DOB": "[DOB REDACTED]",
    "EMAIL": "[EMAIL REDACTED]",
    "ADDRESS": "[ADDRESS REDACTED]",
    "IP": "[IP REDACTED]",
    "NAME": "[NAME REDACTED]",
    "ORGANIZATION": "[ORGANIZATION REDACTED]",
    "DATETIME": "[DATE REDACTED]",
    "URL": "[URL REDACTED]",
    "PERSONTYPE": "[PERSON TYPE REDACTED]",
    "PII": "[PII REDACTED]",
}

# Higher index = stronger. When spans overlap, the stronger category labels the merged span.
_PRIORITY = (
    "PII",
    "PERSONTYPE",
    "URL",
    "DATETIME",
    "ORGANIZATION",
    "NAME",
    "ADDRESS",
    "EMAIL",
    "DOB",
    "ID",
    "IP",
    "PHONE",
    "IBAN",
    "ROUTING",
    "ACCOUNT",
    "SSN",
    "CARD",
)
_RANK = {name: index for index, name in enumerate(_PRIORITY)}

# Azure AI Language PII category (lower-case) -> token category key. Unknown categories become "PII".
MANAGED_CATEGORY_MAP: Dict[str, str] = {
    "person": "NAME",
    "persontype": "PERSONTYPE",
    "phonenumber": "PHONE",
    "organization": "ORGANIZATION",
    "address": "ADDRESS",
    "email": "EMAIL",
    "url": "URL",
    "ipaddress": "IP",
    "datetime": "DATETIME",
    "ussocialsecuritynumber": "SSN",
    "usindividualtaxpayeridentification": "SSN",
    "creditcardnumber": "CARD",
    "abaroutingnumber": "ROUTING",
    "internationalbankingaccountnumber": "IBAN",
    "usbankaccountnumber": "ACCOUNT",
    "swiftcode": "ID",
    "usdriverslicensenumber": "ID",
    "usukpassportnumber": "ID",
    "driverslicensenumber": "ID",
    "passportnumber": "ID",
    "taxidentificationnumber": "ID",
}

#: Low-sensitivity managed categories a deployment may *explicitly* allow through (DPO decision, default none).
ALLOWABLE_CATEGORIES = frozenset({"organization", "datetime", "persontype", "url"})


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    category: str


def map_managed_category(category: object) -> str:
    """Token category for a managed-service category string; never echoes the service text."""
    return MANAGED_CATEGORY_MAP.get(str(category or "").strip().lower(), "PII")


# --------------------------------------------------------------------------------------------- checksums
def luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def aba_valid(digits: str) -> bool:
    """ABA routing-number checksum (3·(d1+d4+d7) + 7·(d2+d5+d8) + (d3+d6+d9)) mod 10 == 0."""
    if not digits.isdigit() or len(digits) != 9:
        return False
    d = [int(c) for c in digits]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + (d[2] + d[5] + d[8])) % 10 == 0


def iban_valid(compact: str) -> bool:
    """IBAN mod-97 check on the compact (no spaces) form."""
    if not 15 <= len(compact) <= 34 or not compact.isalnum():
        return False
    rearranged = compact[4:] + compact[:4]
    number = "".join(str(int(char, 36)) for char in rearranged)
    return int(number) % 97 == 1


# ------------------------------------------------------------------------------------------------ patterns
_NUMBER_GROUP = re.compile(r"\d(?:[ \-.]?\d)*")
_DATE_SHAPE = re.compile(r"^(?:\d{4}[ \-.]\d{1,2}[ \-.]\d{1,2}|\d{1,2}[ \-.]\d{1,2}[ \-.]\d{2,4})$")
_LOCAL_PHONE_SHAPE = re.compile(r"^\d{3}[ \-.]\d{4}$")

_SSN = re.compile(r"(?<!\d)\d{3}[ \-.]\d{2}[ \-.]\d{4}(?!\d)")
_PHONE_US = re.compile(r"(?<!\d)(?:\+?1[ .\-]?)?(?:\(\d{3}\)|\d{3})[ .\-]?\d{3}[ .\-]?\d{4}(?!\d)")
_PHONE_INTL = re.compile(r"(?<![\w+])\+\d{1,3}[ .\-]?(?:\(?\d{1,4}\)?[ .\-]?){2,5}\d{2,4}(?!\d)")
_EMAIL = re.compile(r"(?<![\w.%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+(?![\w\-])")
_SPOKEN_EMAIL = re.compile(
    r"\b[a-z0-9]{1,30}(?:\s+(?:dot|underscore|dash)\s+[a-z0-9]{1,30}){0,4}\s+at\s+"
    r"[a-z0-9]{1,30}(?:\s+dot\s+[a-z0-9]{1,30}){0,3}\s+dot\s+(?:com|org|net|edu|gov|io|co|us|uk|info|biz)\b",
    re.IGNORECASE,
)
_IPV4 = re.compile(
    # A sentence-ending period after the address is fine; a further ".<digit>" (e.g. a version string) is not an IP.
    r"(?<!\d)(?<!\d\.)(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?!\d|\.\d)"
)
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{1,4}:){5,7}[0-9A-Fa-f]{1,4}(?![\w:])")
_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])")

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_EXPR = (
    r"(?:\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}"
    r"|\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2}"
    rf"|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{2,4}})?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?:,?\s+\d{{2,4}})?)"
)
_DOB = re.compile(
    r"(?:date\s+of\s+birth|d\.?o\.?b\.?|born(?:\s+on)?|birth\s?date|birthday)\W{0,12}(?P<n>" + _DATE_EXPR + ")",
    re.IGNORECASE,
)

_STREET_SUFFIX = (
    r"(?:street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|court|ct|way|place|pl|terrace|ter|"
    r"parkway|pkwy|circle|cir|highway|hwy|trail|trl|square|sq)"
)
_STREET_ADDRESS = re.compile(
    r"(?<![\d])\d{1,6}\s+(?:[A-Za-z0-9.'\-]+\s+){1,4}?" + _STREET_SUFFIX
    + r"\b\.?(?:,?\s*(?:apt|apartment|suite|ste|unit|#)\.?\s*[\w\-]{1,8})?",
    re.IGNORECASE,
)
_PO_BOX = re.compile(r"\bP\.?\s?O\.?\s+Box\s+\d{1,8}\b", re.IGNORECASE)
_CITY_STATE_ZIP = re.compile(r"\b[A-Z][A-Za-z.'\-]*(?:\s+[A-Z][A-Za-z.'\-]*){0,3},?\s+[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
_ZIP4 = re.compile(r"(?<!\d)\d{5}-\d{4}(?!\d)")

_ACCOUNT_CTX = re.compile(
    r"\b(?:account|acct|a/c|routing|aba|iban|swift|card)(?:\s+(?:number|no\.?|num|id|#))?"
    r"(?:\s+(?:is|was|ending\s+in|ending\s+with))?\s*[:#\-]?\s*"
    r"(?P<n>[A-Za-z]{0,3}[\-\s]?\d[\d\-\s]{2,40}\d)",
    re.IGNORECASE,
)
_GENERIC_ID_CTX = re.compile(
    r"\b(?:policy|member|customer|client|portfolio|reference|confirmation|case|ticket)"
    r"(?:\s+(?:number|no\.?|num|id|#))?(?:\s+(?:is|was))?\s*[:#\-]?\s*"
    r"(?P<n>[A-Za-z]{0,3}[\-\s]?\d[\d\-\s]{3,40}\d)",
    re.IGNORECASE,
)
_LAST_FOUR = re.compile(
    r"\b(?:ending|last\s+four|last\s+4)(?:\s+(?:in|with|digits|of))*\s*[:#\-]?\s*(?P<n>\d{4})(?!\d)",
    re.IGNORECASE,
)

_SPOKEN_DIGITS = re.compile(
    r"\b(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|double|triple)\b[\s,.\-]*){6,}",
    re.IGNORECASE,
)
# Tiny "my name is Jane Doe" heuristic (best effort; the managed service is the real name detector).
_NAME_INTRO = re.compile(
    r"(?i:my\s+name\s+is|my\s+name's|name\s+is|call\s+me|this\s+is\s+(?:mr|mrs|ms|dr)\.?)\s+"
    r"(?P<n>[A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){0,2})"
)


def _digit_group_spans(text: str) -> List[Span]:
    spans: List[Span] = []
    for match in _NUMBER_GROUP.finditer(text):
        group = match.group()
        digits = re.sub(r"\D", "", group)
        count = len(digits)
        if count < 7:
            continue
        if _DATE_SHAPE.match(group):
            continue  # a plain date is not an identifier (DOB is handled by the contextual validator)
        if 13 <= count <= 19 and luhn_valid(digits):
            spans.append(Span(match.start(), match.end(), "CARD"))
        elif count >= 8:
            spans.append(Span(match.start(), match.end(), "ID"))
        elif _LOCAL_PHONE_SHAPE.match(group):
            spans.append(Span(match.start(), match.end(), "PHONE"))
    return spans


def _iban_spans(text: str) -> List[Span]:
    spans: List[Span] = []
    for match in _IBAN.finditer(text):
        if iban_valid(match.group().replace(" ", "")):
            spans.append(Span(match.start(), match.end(), "IBAN"))
    return spans


def _group_spans(pattern: re.Pattern[str], text: str, category: str, group: str = "n") -> List[Span]:
    return [Span(m.start(group), m.end(group), category) for m in pattern.finditer(text) if m.end(group) > m.start(group)]


def _plain_spans(pattern: re.Pattern[str], text: str, category: str) -> List[Span]:
    return [Span(m.start(), m.end(), category) for m in pattern.finditer(text) if m.end() > m.start()]


def _account_context_spans(text: str) -> List[Span]:
    """Digits after an "account/routing/IBAN ..." context word; the context word picks the token category."""
    spans: List[Span] = []
    for match in _ACCOUNT_CTX.finditer(text):
        lead = match.group().lower()
        if lead.startswith(("routing", "aba")):
            category = "ROUTING"
        elif lead.startswith("iban"):
            category = "IBAN"
        else:
            category = "ACCOUNT"
        if match.end("n") > match.start("n"):
            spans.append(Span(match.start("n"), match.end("n"), category))
    return spans


def find_pii_spans(text: str) -> List[Span]:
    """All deterministic PII spans in ``text`` (unmerged). Never logs or returns the matched text."""
    if not text:
        return []
    spans: List[Span] = []
    spans += _plain_spans(_SSN, text, "SSN")
    spans += _digit_group_spans(text)
    spans += _iban_spans(text)
    spans += _plain_spans(_PHONE_US, text, "PHONE")
    spans += _plain_spans(_PHONE_INTL, text, "PHONE")
    spans += _plain_spans(_EMAIL, text, "EMAIL")
    spans += _plain_spans(_SPOKEN_EMAIL, text, "EMAIL")
    spans += _plain_spans(_IPV4, text, "IP")
    spans += _plain_spans(_IPV6, text, "IP")
    spans += _group_spans(_DOB, text, "DOB")
    spans += _plain_spans(_STREET_ADDRESS, text, "ADDRESS")
    spans += _plain_spans(_PO_BOX, text, "ADDRESS")
    spans += _plain_spans(_CITY_STATE_ZIP, text, "ADDRESS")
    spans += _plain_spans(_ZIP4, text, "ADDRESS")
    spans += _account_context_spans(text)
    spans += _group_spans(_GENERIC_ID_CTX, text, "ACCOUNT")
    spans += _group_spans(_LAST_FOUR, text, "ACCOUNT")
    spans += _plain_spans(_SPOKEN_DIGITS, text, "ID")
    spans += _group_spans(_NAME_INTRO, text, "NAME")
    return spans


def contains_pii(text: str) -> bool:
    """Residual scan: True when any deterministic validator still matches ``text``."""
    return bool(find_pii_spans(text))


def _stronger(first: str, second: str) -> str:
    return first if _RANK.get(first, 0) >= _RANK.get(second, 0) else second


def merge_spans(spans: Iterable[Span]) -> List[Span]:
    """Union overlapping spans (the stronger category labels the merge); drop empty spans."""
    merged: List[Span] = []
    for span in sorted((s for s in spans if s.end > s.start), key=lambda s: (s.start, -s.end)):
        if merged and span.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = Span(last.start, max(last.end, span.end), _stronger(last.category, span.category))
        else:
            merged.append(span)
    return merged


def apply_spans(text: str, spans: Iterable[Span]) -> Tuple[str, Dict[str, int]]:
    """Replace each (merged) span with its category token; return the new text and per-category counts."""
    pieces: List[str] = []
    counts: Dict[str, int] = {}
    cursor = 0
    for span in merge_spans(spans):
        start, end = max(span.start, cursor), min(span.end, len(text))
        if end <= start:
            continue
        pieces.append(text[cursor:start])
        pieces.append(TOKENS.get(span.category, TOKENS["PII"]))
        key = span.category.lower()
        counts[key] = counts.get(key, 0) + 1
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), counts


__all__ = [
    "ALLOWABLE_CATEGORIES",
    "MANAGED_CATEGORY_MAP",
    "Span",
    "TOKENS",
    "aba_valid",
    "apply_spans",
    "contains_pii",
    "find_pii_spans",
    "iban_valid",
    "luhn_valid",
    "map_managed_category",
    "merge_spans",
]
