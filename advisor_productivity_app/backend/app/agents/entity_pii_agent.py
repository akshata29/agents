"""Entity / PII agent (GA Microsoft Agent Framework, P02-T04).

Two deliberately separate jobs:

* **PII detection / redaction** is done by the managed Azure AI Language service through
  :class:`~app.privacy.pii_service.PiiRedactionService` (keyless Entra credential) plus the deterministic validators.
  **No LLM is involved** and no raw value is ever returned: only the redacted text, per-category counts and a risk level.
  Raw text accepted here goes to the PII service and nowhere else.
* **Investment-entity extraction** is a GA ``Agent`` on the ``fast`` role. It receives :class:`RedactedText` only, so a
  plain ``str`` is rejected before any model call (:class:`~app.privacy.redacted.RawTextRejected`).

Output contracts of the previous implementation are preserved (``extract_all``, ``extract_entities``, ``detect_pii``,
``redact_pii``, ``extract_ticker_symbols``) except where privacy requires otherwise: there is no ``original_text``, no
``redaction_map`` and no raw PII value anywhere, and the ``people`` category is no longer produced (names are redacted
before extraction). ``organizations`` / ``dates`` are only available when a data-protection owner has explicitly allowed
those low-sensitivity managed categories (``PII_ALLOWED_CATEGORIES``).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Union

import structlog
from accelerator_common.foundry import ModelRole

from ..llm import JSON_OBJECT_FORMAT, AdvisorConfigError, AdvisorLLM
from ..privacy.pii_service import PiiRedactionService
from ..privacy.redacted import RedactedText, require_redacted
from ..privacy.validators import TOKENS, contains_pii
from .common import REDACTION_NOTICE, as_dict, as_list, short_str, utc_now_iso, wrap_transcript

logger = structlog.get_logger(__name__)

ENTITY_CATEGORIES = [
    "ticker_symbols",
    "mutual_funds",
    "etfs",
    "bonds",
    "investment_amounts",
    "percentages",
    "account_types",
    "investment_products",
    "financial_institutions",
    "regulatory_terms",
]
_EXTRA_CATEGORIES = ("organizations", "dates")
_ALLOWED_OUTPUT = frozenset(ENTITY_CATEGORIES) | frozenset(_EXTRA_CATEGORIES)
_MAX_ITEMS_PER_CATEGORY = 50
_MAX_VALUE_CHARS = 200

# Token category -> the public PII type name used in API responses (counts only; never values).
_PII_LABELS: Dict[str, str] = {
    "SSN": "ssn",
    "CARD": "credit_cards",
    "ACCOUNT": "account_numbers",
    "ROUTING": "routing_numbers",
    "IBAN": "iban_accounts",
    "ID": "government_ids",
    "PHONE": "phone_numbers",
    "DOB": "dates_of_birth",
    "EMAIL": "email_addresses",
    "ADDRESS": "addresses",
    "IP": "ip_addresses",
    "NAME": "names",
    "ORGANIZATION": "organizations",
    "DATETIME": "dates",
    "URL": "urls",
    "PERSONTYPE": "person_types",
    "PII": "other_pii",
}
# Accepted spellings for ``replacement_patterns`` keys (previous API names included).
_LABEL_TO_CATEGORY: Dict[str, str] = {label: category for category, label in _PII_LABELS.items()}
_LABEL_TO_CATEGORY.update({"drivers_license": "ID", "phone": "PHONE", "email": "EMAIL", "account_number": "ACCOUNT"})
_HIGH_RISK = frozenset({"SSN", "CARD", "ACCOUNT", "ROUTING", "IBAN", "ID"})
_MEDIUM_RISK = frozenset({"DOB", "ADDRESS", "PHONE"})
_REPLACEMENT_RE = re.compile(r"^[A-Za-z\[\] *#\-]{1,32}$")

_TICKER_RE = re.compile(r"\b[A-Z]{1,5}\b")
_TOKEN_SCRUB_RE = re.compile(r"\[[A-Z ]+ REDACTED\]|ACCT-\*+|\*{2,}[-*]*")
_NOT_TICKERS = frozenset(
    {"I", "A", "US", "UK", "CEO", "CFO", "CTO", "VP", "LLC", "INC", "ETF", "IRA", "SEP", "USD", "AM", "PM", "OK"}
)

_SYSTEM_PROMPT = (
    "You are a financial entity extraction assistant for investment advisory conversations. "
    "Extract investment-related entities accurately and only from the provided text. "
    f"{REDACTION_NOTICE} Respond with a single JSON object and nothing else."
)


def _by_label(counts: Dict[str, int]) -> Dict[str, int]:
    """``{token category: count}`` -> ``{public PII type name: count}``.

    Category keys are matched case-insensitively (the redaction service reports lower-case category keys, the label
    table is keyed by the upper-case token category), and counts of categories that share a label are added.
    """
    totals: Dict[str, int] = {}
    for key, count in counts.items():
        if count > 0:
            label = _PII_LABELS.get(str(key).strip().upper(), "other_pii")
            totals[label] = totals.get(label, 0) + count
    return dict(sorted(totals.items()))


def _risk_level(counts: Dict[str, int]) -> str:
    present = {str(key).strip().upper() for key, count in counts.items() if count > 0}
    if not present:
        return "none"
    if present & _HIGH_RISK:
        return "high"
    if present & _MEDIUM_RISK:
        return "medium"
    return "low"


def pii_summary_from_counts(counts: Dict[str, int], source: str) -> Dict[str, Any]:
    """Counts-only PII summary (public type names, never values) for any ``{token category: count}`` mapping."""
    positive = {key: count for key, count in counts.items() if count > 0}
    return {
        "pii_found": bool(positive),
        "pii_count": sum(positive.values()),
        "pii_by_type": _by_label(positive),
        "risk_level": _risk_level(positive),
        "detected_at": utc_now_iso(),
        "redaction_source": source,
    }


def _pii_summary(redacted: RedactedText) -> Dict[str, Any]:
    return pii_summary_from_counts(redacted.counts, redacted.source)


def _clean_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    return short_str(value, _MAX_VALUE_CHARS)


def _clean_entities(raw: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Keep known categories only, bound sizes, and drop any item that itself looks like PII."""
    cleaned: Dict[str, List[Dict[str, Any]]] = {}
    for category, items in as_dict(raw).items():
        if category not in _ALLOWED_OUTPUT:
            continue
        kept: List[Dict[str, Any]] = []
        for item in as_list(items)[:_MAX_ITEMS_PER_CATEGORY]:
            if not isinstance(item, dict):
                continue
            entry = {str(key)[:64]: _clean_value(value) for key, value in item.items() if not isinstance(value, (dict, list))}
            if any(isinstance(value, str) and contains_pii(value) for value in entry.values()):
                continue
            if entry:
                kept.append(entry)
        if kept:
            cleaned[category] = kept
    return cleaned


class EntityPIIAgent:
    """Investment entity extraction (LLM, redacted text only) and managed PII detection/redaction (no LLM)."""

    def __init__(
        self,
        settings: Any,
        llm: Optional[AdvisorLLM],
        pii: PiiRedactionService,
        name: str = "entity_pii",
        description: str = "Extracts investment entities and reports/redacts PII with the managed Azure AI Language service",
    ) -> None:
        self.app_settings = settings
        self.name = name
        self.description = description
        # ``llm`` may be ``None``: PII detection/redaction and ticker scanning never use a model, so an unavailable model
        # must not take the privacy tooling down with it. Only ``extract_entities`` needs the model.
        self._llm = llm
        self._pii = pii
        self._agent: Optional[Any] = None
        self.entity_categories = list(ENTITY_CATEGORIES)

    @property
    def capabilities(self) -> List[str]:
        return [
            "entity_extraction",
            "pii_detection",
            "pii_redaction",
            "ticker_extraction",
            "amount_extraction",
            "compliance_tagging",
        ]

    def _extraction_agent(self) -> Any:
        if self._llm is None:
            raise AdvisorConfigError("model_not_configured")
        if self._agent is None:
            self._agent = self._llm.build_agent(
                ModelRole.FAST,
                name=f"{self.name}_extraction",
                instructions=_SYSTEM_PROMPT,
                response_format=JSON_OBJECT_FORMAT,
            )
        return self._agent

    async def _as_redacted(self, text: Union[str, RedactedText]) -> RedactedText:
        """Raw text is redacted by the managed service first; already-redacted text passes through."""
        if isinstance(text, RedactedText):
            return text
        return await self._pii.redact_text(text)

    # ------------------------------------------------------------------------------------------- extraction
    async def extract_all(self, text: Union[str, RedactedText], redact_pii: bool = True) -> Dict[str, Any]:
        """Entities (LLM, redacted text only) + PII summary (managed service) in one result.

        ``text`` may be raw (it is redacted by the managed service before anything else happens) or already
        :class:`RedactedText`. Raises :class:`~app.privacy.redacted.PiiRedactionDenied` when it cannot be redacted.
        """
        redacted = await self._as_redacted(text)
        logger.info("entity_pii.extract_all", text_length=len(redacted), redact=redact_pii)
        entities = await self.extract_entities(redacted)
        pii_data = _pii_summary(redacted)
        return {
            "entities": entities,
            "pii": pii_data,
            "redacted_text": redacted.text if redact_pii else None,
            "metadata": {
                "text_length": len(redacted),
                "entity_count": sum(len(v) for v in entities.values()),
                "pii_count": pii_data["pii_count"],
                "redacted": redact_pii,
                "redaction_source": redacted.source,
                "analyzed_at": utc_now_iso(),
                "agent": self.name,
            },
        }

    async def extract_entities(self, text: RedactedText) -> Dict[str, List[Dict[str, Any]]]:
        """Extract investment entities from **redacted** text (a plain ``str`` raises ``RawTextRejected``)."""
        redacted = require_redacted(text, "entity extraction input")
        if not redacted.text.strip():
            return {}
        prompt = f"""Extract investment-related entities from the transcript below.

{wrap_transcript(redacted)}

Extract and categorize:
1. ticker_symbols: stock ticker symbols (e.g. AAPL, MSFT)
2. mutual_funds: mutual fund names
3. etfs: exchange-traded fund names
4. bonds: bond types or specific bonds (e.g. Municipal Bonds, Treasury Notes)
5. investment_amounts: dollar amounts (e.g. $50,000, $1.2M)
6. percentages: percentage allocations or returns (e.g. 60% stocks, 5% return)
7. account_types: investment account types (e.g. 401(k), IRA, Roth IRA, Brokerage)
8. investment_products: other products (e.g. Annuities, CDs, Money Market)
9. financial_institutions: banks, brokerages, fund companies
10. regulatory_terms: compliance-related terms (e.g. fiduciary, suitability)
11. organizations: company names that are not financial institutions (omit when redacted)
12. dates: time references (e.g. Q4 2025, next month)

Return JSON with this structure (omit empty categories; never invent entities that are not in the text):
{{
    "ticker_symbols": [{{"symbol": "AAPL", "company": "Apple Inc.", "mentions": 2}}],
    "mutual_funds": [{{"name": "...", "ticker": "..."}}],
    "etfs": [{{"name": "...", "ticker": "..."}}],
    "bonds": [{{"type": "...", "details": "..."}}],
    "investment_amounts": [{{"amount": "$50,000", "context": "..."}}],
    "percentages": [{{"value": "60%", "context": "..."}}],
    "account_types": [{{"type": "401(k)", "context": "..."}}],
    "investment_products": [{{"product": "...", "details": "..."}}],
    "financial_institutions": [{{"name": "...", "type": "..."}}],
    "regulatory_terms": [{{"term": "fiduciary", "context": "..."}}],
    "organizations": [{{"name": "...", "context": "..."}}],
    "dates": [{{"date": "October 2025", "type": "Month-Year"}}]
}}"""
        agent = self._extraction_agent()  # raises AdvisorConfigError first when there is no model
        result = await self._llm.run_json(agent, prompt, purpose="entity_extraction")  # type: ignore[union-attr]
        entities = _clean_entities(result)
        logger.info(
            "entity_pii.entities_extracted",
            category_count=len(entities),
            total_entities=sum(len(v) for v in entities.values()),
        )
        return entities

    # ------------------------------------------------------------------------------------- PII (no LLM involved)
    async def detect_pii(self, text: Union[str, RedactedText]) -> Dict[str, Any]:
        """PII summary from the managed service: types, counts and a risk level. Never any raw value."""
        redacted = await self._as_redacted(text)
        summary = _pii_summary(redacted)
        logger.info("entity_pii.pii_detected", pii_count=summary["pii_count"], risk=summary["risk_level"])
        return summary

    async def redact_pii(
        self, text: Union[str, RedactedText], replacement_patterns: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """Redacted text + a count summary. The original text and any value map are never returned.

        ``replacement_patterns`` may substitute the *token* used for a category (keys are the public PII type names,
        e.g. ``{"ssn": "[SSN]"}``). A replacement must be short, contain no digits and must not itself look like PII.
        """
        redacted = await self._as_redacted(text)
        output = redacted.text
        for label, replacement in (replacement_patterns or {}).items():
            category = _LABEL_TO_CATEGORY.get(str(label).strip().lower())
            if category is None or not isinstance(replacement, str):
                continue
            if not _REPLACEMENT_RE.match(replacement) or contains_pii(replacement):
                continue
            output = output.replace(TOKENS[category], replacement)
        counts = redacted.counts
        return {
            "redacted_text": output,
            "redactions_made": sum(counts.values()),
            "redactions_by_type": _by_label(counts),
            "pii_risk_level": _risk_level(counts),
            "redaction_source": redacted.source,
        }

    # ------------------------------------------------------------------------------------------ tickers (regex)
    async def extract_ticker_symbols(self, text: RedactedText) -> List[Dict[str, Any]]:
        """Heuristic ticker scan over **redacted** text (no model call). The first occurrence of each symbol wins."""
        redacted = require_redacted(text, "ticker extraction input")
        body = _TOKEN_SCRUB_RE.sub(lambda match: " " * len(match.group(0)), redacted.text)
        seen: Dict[str, Dict[str, Any]] = {}
        for match in _TICKER_RE.finditer(body):
            symbol = match.group(0)
            if symbol in _NOT_TICKERS or symbol in seen:
                continue
            start = max(0, match.start() - 50)
            end = min(len(redacted.text), match.end() + 50)
            seen[symbol] = {"symbol": symbol, "context": redacted.text[start:end].strip(), "position": match.start()}
        return list(seen.values())

    def get_capabilities(self) -> Dict[str, Any]:
        """Capability description (no secrets, no endpoints)."""
        return {
            "agent_name": self.name,
            "description": self.description,
            "capabilities": self.capabilities,
            "entity_categories": self.entity_categories,
            "pii_types": sorted(set(_PII_LABELS.values())),
            "output_formats": ["json"],
            "specialized_features": [
                "investment_entity_extraction",
                "managed_pii_detection_and_redaction",
                "ticker_symbol_extraction",
                "compliance_tagging",
            ],
            "pii_backend": "azure_ai_language",
        }


__all__ = ["ENTITY_CATEGORIES", "EntityPIIAgent", "pii_summary_from_counts"]
