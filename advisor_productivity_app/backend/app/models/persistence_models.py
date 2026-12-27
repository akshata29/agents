"""
Persistence data models for the Advisor Productivity application.

Documents are stored in the pre-provisioned ``advisor_sessions`` Cosmos container (partition key ``/session_id``).

Privacy invariants (COND-PRIV-01 / COND-PRIV-02) enforced here and re-checked by the repository:

* ``user_id`` is the authenticated owner (Entra object id). It is required: there is no default advisor.
* ``transcript`` holds **redacted** segments only. Every segment must carry the redaction marker written by
  ``RedactedSegment.to_public_dict()``; a segment without it is rejected, so a raw segment cannot be persisted
  through this model by accident.
* No client or advisor name fields exist (they were free-text PII in the previous schema).
* Derived analytics (sentiment, recommendations, entities, summaries) are produced from redacted text only.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .ids import validate_session_id

DOC_TYPE = "advisor_session"
_ALLOWED_REDACTION_SOURCES = frozenset({"azure_language_pii", "local_dev_regex", "empty"})


def session_doc_id(session_id: str) -> str:
    """Deterministic document id: one document per session, so a re-save upserts instead of duplicating."""
    return f"{DOC_TYPE}:{validate_session_id(session_id)}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AdvisorSession(BaseModel):
    """An advisor-client conversation session (redacted content only)."""

    model_config = ConfigDict(extra="ignore")

    id: str = ""
    data_type: str = Field(default=DOC_TYPE)
    session_id: str
    user_id: str  # authenticated owner; never a client-supplied value

    # Session metadata
    created_at: datetime = Field(default_factory=_utcnow)
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None

    # Session status
    status: str = "active"  # active, completed, archived

    # Transcript data (redacted segments only; see module docstring)
    transcript: List[Dict[str, Any]] = Field(default_factory=list)
    total_words: int = 0
    exchange_count: int = 0

    # Analytics data (derived from redacted text only)
    sentiment_data: Optional[Dict[str, Any]] = None
    recommendations: Optional[Dict[str, Any]] = None
    entities: Optional[Dict[str, Any]] = None

    # Summary data (multi-persona)
    summaries: Optional[Dict[str, Dict[str, Any]]] = None  # {persona: summary_data}

    # Advisor-confirmed structured profile (sole basis for product selection) and coaching signals
    client_profile: Optional[Dict[str, Any]] = None
    investment_readiness_score: Optional[float] = None  # coaching context only; never used for selection
    risk_tolerance: Optional[str] = None  # taken from the CONFIRMED profile only, never inferred
    key_topics: List[str] = Field(default_factory=list)
    key_phrases: List[str] = Field(default_factory=list)

    # Decisions and actions
    decisions_count: int = 0
    action_items_count: int = 0

    # Technical metadata
    audio_quality: Optional[str] = None
    transcription_confidence: Optional[float] = None
    redaction: Optional[Dict[str, Any]] = None  # {"source": ..., "entities": {category: count}} content-free

    @model_validator(mode="after")
    def _bind_identity_and_redaction(self) -> "AdvisorSession":
        validate_session_id(self.session_id)
        if not self.user_id or not str(self.user_id).strip():
            raise ValueError("user_id (authenticated owner) is required")
        if self.data_type != DOC_TYPE:
            raise ValueError("unexpected document type")
        object.__setattr__(self, "id", session_doc_id(self.session_id))
        for segment in self.transcript:
            marker = segment.get("redaction") if isinstance(segment, dict) else None
            if not isinstance(marker, dict) or marker.get("source") not in _ALLOWED_REDACTION_SOURCES:
                raise ValueError("transcript segments must be redacted (missing redaction marker)")
        return self


class SessionSearchResult(BaseModel):
    """Lightweight model for session list/search results (no transcript content)."""

    session_id: str
    created_at: datetime
    ended_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None
    status: str
    exchange_count: int = 0
    investment_readiness_score: Optional[float] = None
    key_topics: List[str] = Field(default_factory=list)


__all__ = ["AdvisorSession", "DOC_TYPE", "SessionSearchResult", "session_doc_id"]
