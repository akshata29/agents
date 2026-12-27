"""Privacy primitives: redacted-only value types, deterministic validators and the managed PII redaction service."""

from .pii_service import MAX_DOC_CHARS, MAX_DOCS_PER_REQUEST, PiiRedactionService, PiiStatus
from .redacted import (
    PiiRedactionDenied,
    RawTextRejected,
    RedactedSegment,
    RedactedText,
    join_segments,
    require_redacted,
    require_redacted_segments,
    safe_speaker_label,
)

__all__ = [
    "MAX_DOCS_PER_REQUEST",
    "MAX_DOC_CHARS",
    "PiiRedactionDenied",
    "PiiRedactionService",
    "PiiStatus",
    "RawTextRejected",
    "RedactedSegment",
    "RedactedText",
    "join_segments",
    "require_redacted",
    "require_redacted_segments",
    "safe_speaker_label",
]
