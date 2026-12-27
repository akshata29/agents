"""Value types that make "redacted text only" a property of the type system (P02-T04, COND-PRIV-02).

The Advisor pipeline order is fixed: **Speech -> managed PII redaction -> LLM agents**. These types encode
the second arrow:

* :class:`RedactedText` can only be *issued* by :class:`app.privacy.pii_service.PiiRedactionService` (through
  :func:`issue_redacted_text`). Constructing one any other way raises :class:`RawTextRejected`.
* Every LLM-facing agent entry point accepts only :class:`RedactedText` / :class:`RedactedSegment`. Handing it a
  plain ``str`` raises :class:`RawTextRejected` *before* any model call, so raw transcript text cannot reach a
  model by accident.
* :class:`PiiRedactionDenied` is the single fail-closed signal. It carries a stable reason **code** only, never
  the text it was asked to redact.

This is a guard against *accidental* data-flow regressions (a structural test additionally pins who may call the
issuer); it is not a substitute for the managed redaction service itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SOURCE_MANAGED = "azure_language_pii"
SOURCE_LOCAL_DEV = "local_dev_regex"
SOURCE_EMPTY = "empty"

# Stable, content-free reason codes carried by PiiRedactionDenied.
REASON_NOT_CONFIGURED = "service_not_configured"
REASON_AUTH = "auth_unavailable"
REASON_UNREACHABLE = "service_unreachable"
REASON_SERVICE_ERROR = "service_error"
REASON_TIMEOUT = "timeout"
REASON_TRUNCATED = "truncated"
REASON_RESIDUAL = "residual_pii"
REASON_INVALID_INPUT = "invalid_input"

_ISSUER = object()  # module-private capability; only issue_redacted_text() / join helpers hold it.


class PiiRedactionDenied(RuntimeError):
    """Text could not be redacted safely; it must be quarantined. ``reason`` is a stable code, never content."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RawTextRejected(TypeError):
    """An LLM-facing function received text that was not issued by the PII redaction service."""


@dataclass(frozen=True)
class RedactedText:
    """Text that has passed PII redaction. Immutable; issue only via :func:`issue_redacted_text`."""

    text: str
    entity_counts: Tuple[Tuple[str, int], ...] = ()
    source: str = SOURCE_MANAGED
    _issuer: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._issuer is not _ISSUER:
            raise RawTextRejected("RedactedText can only be issued by the PII redaction service")

    @property
    def counts(self) -> Dict[str, int]:
        return dict(self.entity_counts)

    @property
    def total_redactions(self) -> int:
        return sum(count for _, count in self.entity_counts)

    @property
    def is_managed(self) -> bool:
        """True only when the managed Azure AI Language service redacted this text."""
        return self.source == SOURCE_MANAGED

    def __len__(self) -> int:
        return len(self.text)

    def __str__(self) -> str:  # safe: the content is already redacted
        return self.text

    @classmethod
    def empty(cls) -> "RedactedText":
        return cls(text="", entity_counts=(), source=SOURCE_EMPTY, _issuer=_ISSUER)

    @classmethod
    def join(cls, parts: Iterable["RedactedText"], sep: str = "\n") -> "RedactedText":
        """Concatenate already-redacted texts (the result is redacted by construction)."""
        items: List[RedactedText] = [require_redacted(part, "joined part") for part in parts]
        totals: Dict[str, int] = {}
        for item in items:
            for key, count in item.entity_counts:
                totals[key] = totals.get(key, 0) + count
        sources = {item.source for item in items if item.source != SOURCE_EMPTY}
        if not sources:
            source = SOURCE_EMPTY
        elif sources == {SOURCE_MANAGED}:
            source = SOURCE_MANAGED
        else:
            source = SOURCE_LOCAL_DEV  # any non-managed part downgrades the whole join
        return cls(
            text=sep.join(item.text for item in items if item.text),
            entity_counts=tuple(sorted(totals.items())),
            source=source,
            _issuer=_ISSUER,
        )


def issue_redacted_text(text: str, entity_counts: Mapping[str, int], source: str) -> RedactedText:
    """Issue a :class:`RedactedText`. **Only** ``PiiRedactionService`` may call this."""
    return RedactedText(
        text=text,
        entity_counts=tuple(sorted((str(k), int(v)) for k, v in entity_counts.items())),
        source=source,
        _issuer=_ISSUER,
    )


_SPEAKER_RE = re.compile(r"^(advisor|client|unknown|speaker[ _-]?\d{1,2}|guest[ _-]?\d{1,2})$", re.IGNORECASE)


def safe_speaker_label(value: Any) -> str:
    """Whitelist a speaker label so a client-supplied value cannot smuggle free text (e.g. a name) through it."""
    text = str(getattr(value, "value", value) or "").strip()
    return re.sub(r"[ -]", "_", text.lower()) if _SPEAKER_RE.match(text) else "unknown"


@dataclass(frozen=True)
class RedactedSegment:
    """One redacted transcript segment (``text`` is a :class:`RedactedText`; the rest is non-textual metadata)."""

    text: RedactedText
    speaker: str = "unknown"
    timestamp: Optional[str] = None
    confidence: Optional[float] = None
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    segment_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, RedactedText):
            raise RawTextRejected("RedactedSegment.text must be a RedactedText")

    def to_public_dict(self) -> Dict[str, Any]:
        """JSON-safe view returned to the authenticated owner (redacted text + non-identifying metadata)."""
        return {
            "text": self.text.text,
            "speaker": self.speaker,
            "timestamp": self.timestamp,
            "confidence": self.confidence,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "segment_id": self.segment_id,
            "redaction": {"source": self.text.source, "entities": self.text.counts},
        }


def require_redacted(value: Any, what: str = "text") -> RedactedText:
    """Return ``value`` if it is :class:`RedactedText`; otherwise raise :class:`RawTextRejected` (no content)."""
    if isinstance(value, RedactedText):
        return value
    raise RawTextRejected(
        f"{what} must be RedactedText issued by the PII redaction service (got {type(value).__name__})"
    )


def require_redacted_segments(values: Optional[Sequence[Any]], what: str = "segments") -> List[RedactedSegment]:
    """Validate a sequence of :class:`RedactedSegment`; reject anything else without echoing it."""
    out: List[RedactedSegment] = []
    for value in values or []:
        if not isinstance(value, RedactedSegment):
            raise RawTextRejected(f"{what} must contain RedactedSegment items (got {type(value).__name__})")
        out.append(value)
    return out


def join_segments(segments: Sequence[RedactedSegment], *, with_speakers: bool = True) -> RedactedText:
    """Render redacted segments as one redacted transcript (``[speaker]: text`` per line)."""
    parts: List[RedactedText] = []
    for segment in require_redacted_segments(segments):
        if not segment.text.text:
            continue
        if with_speakers:
            parts.append(
                RedactedText(
                    text=f"[{segment.speaker}]: {segment.text.text}",
                    entity_counts=segment.text.entity_counts,
                    source=segment.text.source,
                    _issuer=_ISSUER,
                )
            )
        else:
            parts.append(segment.text)
    return RedactedText.join(parts, sep="\n")


__all__ = [
    "PiiRedactionDenied",
    "REASON_AUTH",
    "REASON_INVALID_INPUT",
    "REASON_NOT_CONFIGURED",
    "REASON_RESIDUAL",
    "REASON_SERVICE_ERROR",
    "REASON_TIMEOUT",
    "REASON_TRUNCATED",
    "REASON_UNREACHABLE",
    "RawTextRejected",
    "RedactedSegment",
    "RedactedText",
    "SOURCE_EMPTY",
    "SOURCE_LOCAL_DEV",
    "SOURCE_MANAGED",
    "issue_redacted_text",
    "join_segments",
    "require_redacted",
    "require_redacted_segments",
    "safe_speaker_label",
]
