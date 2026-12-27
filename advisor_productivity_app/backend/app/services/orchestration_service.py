"""Owner-bound, redacted-only advisor session orchestration (P02-T04).

This service is the single place where advisor sessions live and where the privacy order is enforced for the *whole*
application (HTTP, WebSocket and the Speech pipeline all go through it)::

    Azure AI Speech  ->  managed Azure AI Language PII redaction  ->  only redacted text to sentiment / entities /
                                                                       summary / recommendation agents

* Every session is **bound to the authenticated principal** (``oid`` of the validated JWT) that created it; every
  operation takes that ``owner`` and refuses a different one (:class:`~app.errors.SessionForbidden`). A client-supplied
  ``user_id`` is never an identity.
* Raw text never enters session state. Client-supplied text is redacted server-side by
  :class:`~app.privacy.pii_service.PiiRedactionService` *before* anything else happens to it; a redaction failure raises
  :class:`~app.privacy.redacted.PiiRedactionDenied` (quarantine) and the text is dropped. Agent methods accept only
  ``RedactedText`` / ``RedactedSegment`` so a plain ``str`` cannot reach a model.
* Client-supplied analysis payloads (``sentiment_data``, ``recommendations``, ``client_profile`` ...) are never used as
  model input: prompts are built from server-held, redacted-derived state only.
* Recommendations are **explicit calls only** (no word-count trigger), selected solely from the advisor-confirmed
  structured profile (:class:`~app.models.profile_models.ConfirmedClientProfile`) and are never released to the client
  (``release_status`` stays ``draft_pending_approval``; the durable approval/audit graph is a later phase, P03).
* State is in-memory and bounded (session count, segments per session, idle expiry). Persistence goes through the
  owner-scoped :class:`~app.persistence.advisor_repository.AdvisorSessionRepository` (database/container are provisioned
  by infrastructure; nothing is created at run time).

Nothing in this module logs transcript text, entity values or exception messages: logs carry session ids, counts and
reason codes only.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import structlog
from fastapi import HTTPException

from ..agents.common import as_dict, as_list, sanitize_context, utc_now_iso
from ..agents.entity_pii_agent import pii_summary_from_counts
from ..agents.planner_agent import SUPPORTED_WORKFLOWS
from ..agents.summarization_agent import PERSONAS
from ..errors import (
    CapacityExceeded,
    InvalidRequest,
    SessionEnded,
    SessionExists,
    SessionForbidden,
    SessionNotFound,
    describe,
)
from ..models.ids import validate_session_id
from ..models.persistence_models import AdvisorSession
from ..models.profile_models import ConfirmedClientProfile
from ..privacy.redacted import (
    SOURCE_EMPTY,
    SOURCE_LOCAL_DEV,
    SOURCE_MANAGED,
    RedactedSegment,
    RedactedText,
    require_redacted_segments,
)
from ..runtime import AdvisorRuntime

logger = structlog.get_logger(__name__)

DEFAULT_WORKFLOW = "standard_advisor_session"
DEFAULT_PERSONAS = ("advisor", "compliance", "client")

#: Registry bounds (memory protection; sessions are short-lived working state, not the system of record).
MAX_SESSIONS = 1000
MAX_SESSIONS_PER_OWNER = 50
MAX_SEGMENTS_PER_SESSION = 4000
MAX_PERSISTED_SEGMENTS = 3000
ENDED_SESSION_TTL_SECONDS = 3600.0
#: Client-supplied segment lists (``/conversation/analyze``, REST summaries) are bounded as well.
MAX_CLIENT_SEGMENTS = 500
#: Per-process ceiling for concurrent model analysis (every analysis is one or two model calls).
MAX_CONCURRENT_ANALYSES = 4
_MAX_HISTORY = 500
_MAX_FLAGS = 50
_MAX_ENTITIES_PER_CATEGORY = 50
_MAX_RECOMMENDATION_HISTORY = 20
_CONTEXT_SEGMENTS = 5

AGENT_KEYS = ("transcription", "sentiment", "recommendations", "entity_pii", "summary")
_ENTITY_IDENTITY_KEYS = (
    "symbol", "name", "amount", "value", "type", "term", "product", "date", "ticker", "details",
)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number == number else None  # NaN is not a score


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


# ---------------------------------------------------------------------------------------------------- state
@dataclass
class SessionState:
    """In-memory working state of one advisor session. Content-bearing fields are redacted-derived only."""

    session_id: str
    owner: str
    workflow_type: str = DEFAULT_WORKFLOW
    status: str = "created"  # created | active | ended
    created_at: str = field(default_factory=utc_now_iso)
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    config: Dict[str, Any] = field(default_factory=dict, repr=False)
    segments: List[RedactedSegment] = field(default_factory=list, repr=False)
    sentiment: Optional[Dict[str, Any]] = field(default=None, repr=False)
    sentiment_history: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    flow: Optional[Dict[str, Any]] = field(default=None, repr=False)
    compliance_flags: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    entities: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict, repr=False)
    pii_counts: Dict[str, int] = field(default_factory=dict, repr=False)
    sources: set = field(default_factory=set, repr=False)
    recommendations: Optional[Dict[str, Any]] = field(default=None, repr=False)
    recommendation_history: List[Dict[str, Any]] = field(default_factory=list, repr=False)
    summaries: Dict[str, Dict[str, Any]] = field(default_factory=dict, repr=False)
    profile: Optional[ConfirmedClientProfile] = field(default=None, repr=False)
    agents_status: Dict[str, str] = field(default_factory=lambda: {key: "idle" for key in AGENT_KEYS})
    quarantined: int = 0
    persisted: bool = False
    touched: float = field(default_factory=time.monotonic, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    adopt_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def redaction_source(self) -> str:
        if SOURCE_LOCAL_DEV in self.sources:
            return SOURCE_LOCAL_DEV
        return SOURCE_MANAGED if SOURCE_MANAGED in self.sources else SOURCE_EMPTY


# ------------------------------------------------------------------------------------------- pure helpers
def sentiment_summary(history: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate of the per-analysis sentiment results (numbers only; ``None`` scores are ignored)."""
    entries = [as_dict(item.get("sentiment")) for item in history if isinstance(item, dict)]
    scores = [score for score in (_number(entry.get("sentiment_score")) for entry in entries) if score is not None]
    readiness = [
        score
        for score in (_number(as_dict(entry.get("investment_readiness")).get("score")) for entry in entries)
        if score is not None
    ]
    flags = [flag for entry in entries for flag in as_list(entry.get("compliance_flags")) if isinstance(flag, dict)]
    if len(scores) < 2:
        trend = "insufficient_data"
    else:
        middle = len(scores) // 2
        difference = (_mean(scores[middle:]) or 0.0) - (_mean(scores[:middle]) or 0.0)
        trend = "improving" if difference > 0.1 else "declining" if difference < -0.1 else "stable"
    last = history[-1].get("timestamp") if history and isinstance(history[-1], dict) else None
    return {
        "total_analyses": len(entries),
        "average_sentiment_score": _mean(scores),
        "average_investment_readiness": _mean(readiness),
        "sentiment_trend": trend,
        "total_emotions_detected": sum(len(as_list(entry.get("investment_emotions"))) for entry in entries),
        "compliance_flags_count": len(flags),
        "high_severity_flags": sum(1 for flag in flags if str(flag.get("severity", "")).lower() in ("high", "critical")),
        "last_analysis": last,
    }


def _entity_key(item: Dict[str, Any]) -> str:
    for key in _ENTITY_IDENTITY_KEYS:
        value = item.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return f"{key}:{str(value).strip().lower()}"
    return json.dumps(item, sort_keys=True, default=str)


def merge_entities(target: Dict[str, List[Dict[str, Any]]], incoming: Any) -> None:
    """Merge a per-segment entity result into the session aggregate (per-category de-duplication and bounds)."""
    for category, items in as_dict(incoming).items():
        bucket = target.setdefault(str(category), [])
        seen = {_entity_key(existing) for existing in bucket}
        for item in as_list(items):
            if not isinstance(item, dict) or len(bucket) >= _MAX_ENTITIES_PER_CATEGORY:
                continue
            key = _entity_key(item)
            if key not in seen:
                seen.add(key)
                bucket.append(dict(item))
        if not bucket:
            target.pop(str(category), None)


def _merge_flags(target: List[Dict[str, Any]], flags: Any) -> None:
    known = {(f.get("type"), f.get("severity"), f.get("description")) for f in target}
    for flag in as_list(flags):
        if not isinstance(flag, dict):
            continue
        key = (flag.get("type"), flag.get("severity"), flag.get("description"))
        if key not in known and len(target) < _MAX_FLAGS:
            known.add(key)
            target.append(dict(flag))


# ---------------------------------------------------------------------------------------------- service
class OrchestrationService:
    """Session registry + redacted-only orchestration of the advisor agents."""

    def __init__(self, runtime: AdvisorRuntime) -> None:
        self._runtime = runtime
        self._sessions: Dict[str, SessionState] = {}
        self._analysis_slots = asyncio.Semaphore(MAX_CONCURRENT_ANALYSES)

    @property
    def runtime(self) -> AdvisorRuntime:
        return self._runtime

    # ---------------------------------------------------------------------------------------- registry
    def _purge(self) -> None:
        now = time.monotonic()
        max_age = (float(self._runtime.settings.max_session_duration_hours) + 1.0) * 3600.0
        for session_id, state in list(self._sessions.items()):
            idle = now - state.touched
            if (state.status == "ended" and idle > ENDED_SESSION_TTL_SECONDS) or idle > max_age:
                self._sessions.pop(session_id, None)

    @staticmethod
    def _clean_id(session_id: Any) -> str:
        try:
            return validate_session_id(session_id)
        except (ValueError, TypeError) as exc:
            raise InvalidRequest("invalid_session_id") from exc

    @staticmethod
    def _clean_owner(owner: Any) -> str:
        if not isinstance(owner, str) or not owner.strip():
            raise InvalidRequest("invalid_principal")
        return owner

    def _new_state(
        self, owner: str, session_id: str, workflow_type: str, config: Optional[Dict[str, Any]] = None
    ) -> SessionState:
        if workflow_type not in SUPPORTED_WORKFLOWS:
            raise InvalidRequest("unsupported_workflow_type")
        self._purge()
        if len(self._sessions) >= MAX_SESSIONS:
            raise CapacityExceeded("session_limit")
        if sum(1 for existing in self._sessions.values() if existing.owner == owner) >= MAX_SESSIONS_PER_OWNER:
            raise CapacityExceeded("owner_session_limit")
        state = SessionState(
            session_id=session_id,
            owner=owner,
            workflow_type=workflow_type,
            config=as_dict(sanitize_context(config or {}, max_depth=2, max_items=10, max_str=64)),
        )
        self._sessions[session_id] = state
        logger.info("advisor.session_created", session_id=session_id, workflow_type=workflow_type)
        return state

    def get_state(self, owner: str, session_id: str) -> SessionState:
        """The caller's session. :class:`SessionNotFound` / :class:`SessionForbidden` otherwise."""
        owner = self._clean_owner(owner)
        state = self._sessions.get(self._clean_id(session_id))
        if state is None:
            raise SessionNotFound()
        if state.owner != owner:
            raise SessionForbidden()
        state.touched = time.monotonic()
        return state

    def find_state(self, owner: str, session_id: str) -> Optional[SessionState]:
        """Like :meth:`get_state` but ``None`` when the session does not exist (a foreign session still raises)."""
        try:
            return self.get_state(owner, session_id)
        except SessionNotFound:
            return None

    def ensure_session(
        self, owner: str, session_id: str, workflow_type: Optional[str] = None, *, activate: bool = True
    ) -> SessionState:
        """Get or implicitly create (and claim) the session for ``owner``. A foreign owner is refused."""
        owner = self._clean_owner(owner)
        session_id = self._clean_id(session_id)
        state = self._sessions.get(session_id)
        if state is not None:
            if state.owner != owner:
                raise SessionForbidden()
            state.touched = time.monotonic()
        else:
            state = self._new_state(owner, session_id, workflow_type or DEFAULT_WORKFLOW)
        if activate and state.status == "created":
            state.status = "active"
            state.started_at = state.started_at or utc_now_iso()
        return state

    @staticmethod
    def _require_open(state: SessionState) -> None:
        if state.status == "ended":
            raise SessionEnded()

    def _bounded_text(self, text: Any) -> str:
        if not isinstance(text, str) or not text.strip():
            raise InvalidRequest("text_required")
        if len(text) > int(self._runtime.settings.max_request_text_chars):
            raise InvalidRequest("text_too_long")
        return text

    # ------------------------------------------------------------------------------------ session lifecycle
    async def create_session(
        self,
        owner: str,
        session_id: str,
        workflow_type: str = DEFAULT_WORKFLOW,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a session for ``owner``. The id must be unused (by anyone)."""
        owner = self._clean_owner(owner)
        session_id = self._clean_id(session_id)
        if session_id in self._sessions:
            raise SessionExists()
        state = self._new_state(owner, session_id, workflow_type or DEFAULT_WORKFLOW, config)
        plan = self._runtime.planner.build_plan(
            state.workflow_type,
            {
                "session_id": session_id,
                "auto_summary": bool(self._runtime.settings.enable_auto_summarization),
            },
        )
        return {
            "session_id": session_id,
            "status": state.status,
            "workflow_type": state.workflow_type,
            "created_at": state.created_at,
            "plan": {
                "data_order": plan["data_order"],
                "steps": [
                    {
                        "id": step["id"],
                        "agent": step["agent"],
                        "mode": step.get("mode"),
                        "dependencies": step.get("dependencies", []),
                    }
                    for step in plan["steps"]
                ],
            },
        }

    async def start_session(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        self._require_open(state)
        async with state.lock:
            if state.status == "created":
                state.status = "active"
                state.started_at = utc_now_iso()
        return {"session_id": state.session_id, "status": "active", "started_at": state.started_at}

    async def set_profile(self, owner: str, session_id: str, profile: ConfirmedClientProfile) -> Dict[str, Any]:
        """Store the advisor-confirmed structured profile (provenance is stamped from the principal, not the client)."""
        state = self.ensure_session(owner, session_id)
        self._require_open(state)
        stamped = profile.stamp(owner)
        async with state.lock:
            state.profile = stamped
        logger.info(
            "advisor.profile_set",
            session_id=state.session_id,
            confirmed=stamped.confirmed,
            complete=stamped.is_complete,
        )
        return {
            "session_id": state.session_id,
            "client_profile": stamped.model_dump(mode="json"),
            "missing_facts": stamped.missing_facts(),
            "selection_ready": stamped.is_complete,
        }

    def get_profile(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        profile = state.profile or ConfirmedClientProfile()
        return {
            "session_id": state.session_id,
            "client_profile": profile.model_dump(mode="json") if state.profile else None,
            "missing_facts": profile.missing_facts(),
            "selection_ready": profile.is_complete,
        }

    # ---------------------------------------------------------------------------------------- ingestion
    async def ingest_text(
        self, owner: str, session_id: str, *, text: str, speaker: str = "unknown", is_final: bool = True
    ) -> RedactedSegment:
        """Redact ``text`` with the managed service (server side), then record the redacted segment."""
        state = self.ensure_session(owner, session_id)
        self._require_open(state)
        bounded = self._bounded_text(text)
        try:
            (segment,) = await self._runtime.pii.redact_segments(
                [
                    {
                        "text": bounded,
                        "speaker": speaker,
                        "timestamp": utc_now_iso(),
                        "segment_id": f"seg-{len(state.segments) + 1}",
                    }
                ]
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.record_quarantine(owner, session_id)
            raise
        await self.ingest_segment(owner, session_id, segment)
        return segment

    async def ingest_segment(self, owner: str, session_id: str, segment: RedactedSegment) -> int:
        """Record an already-redacted segment. Returns the number of segments held."""
        (segment,) = require_redacted_segments([segment])
        state = self.ensure_session(owner, session_id)
        self._require_open(state)
        async with state.lock:
            if len(state.segments) >= MAX_SEGMENTS_PER_SESSION:
                raise CapacityExceeded("segment_limit")
            state.segments.append(segment)
            state.sources.add(segment.text.source)
            for category, count in segment.text.counts.items():
                state.pii_counts[category] = state.pii_counts.get(category, 0) + int(count)
            state.agents_status["transcription"] = "active"
            return len(state.segments)

    async def record_quarantine(self, owner: str, session_id: str) -> int:
        """Count a segment that was dropped because it could not be redacted (the text itself is already gone)."""
        state = self.find_state(owner, session_id)
        if state is None:
            return 0
        async with state.lock:
            state.quarantined += 1
            return state.quarantined

    def segments(self, owner: str, session_id: str) -> List[RedactedSegment]:
        return list(self.get_state(owner, session_id).segments)

    # ---------------------------------------------------------------------------------------- analysis
    async def analyze_segment(self, owner: str, session_id: str, segment: RedactedSegment) -> Dict[str, Any]:
        """Sentiment (coaching context) + entities for one redacted segment, run concurrently.

        Individual agent failures are reported as content-free codes in ``errors``; they never raise.
        """
        (segment,) = require_redacted_segments([segment])
        state = self.get_state(owner, session_id)
        settings = self._runtime.settings
        outcome: Dict[str, Any] = {
            "sentiment": None,
            "entity_update": None,
            "errors": [],
            "agents_executed": [],
            "skipped": None,
        }
        # Cost/noise control for the per-segment agents only; it is NOT a trigger for any recommendation.
        if len(segment.text.text.split()) < int(settings.min_words_for_analysis):
            outcome["skipped"] = "below_min_words"
            return outcome

        async with state.lock:
            prior = [item for item in state.segments if item is not segment][-_CONTEXT_SEGMENTS:]

        async def _sentiment() -> Dict[str, Any]:
            return await self._runtime.sentiment.analyze_investment_sentiment(
                segment.text, session_id, segment.speaker, {"conversation_history": prior}
            )

        async def _entities() -> Dict[str, Any]:
            return await self._runtime.entity.extract_all(segment.text, redact_pii=False)

        jobs: List[tuple] = [("entity_pii", _entities())]
        if settings.sentiment_analysis_enabled:
            jobs.insert(0, ("sentiment", _sentiment()))
        async with self._analysis_slots:
            results = await asyncio.gather(*(job for _, job in jobs), return_exceptions=True)

        updates: Dict[str, Dict[str, Any]] = {}
        for (name, _), result in zip(jobs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                code = describe(result).code
                outcome["errors"].append({"agent": name, "error": code})
                logger.warning(
                    "advisor.analysis_failed",
                    agent=name,
                    error=code,
                    error_type=type(result).__name__,
                    session_id=session_id,
                )
                state.agents_status[name] = "error"
                continue
            outcome["agents_executed"].append(name)
            updates[name] = result

        async with state.lock:
            sentiment_result = updates.get("sentiment")
            if sentiment_result is not None:
                self._record_sentiment_locked(state, sentiment_result)
                outcome["sentiment"] = sentiment_result
            entity_result = updates.get("entity_pii")
            if entity_result is not None:
                merge_entities(state.entities, entity_result.get("entities"))
                state.agents_status["entity_pii"] = "active"
                outcome["entity_update"] = self._entity_aggregate_locked(state)
        return outcome

    def _record_sentiment_locked(self, state: SessionState, result: Dict[str, Any]) -> None:
        state.sentiment = result
        state.sentiment_history.append({"timestamp": utc_now_iso(), "sentiment": result})
        del state.sentiment_history[:-_MAX_HISTORY]
        _merge_flags(state.compliance_flags, result.get("compliance_flags"))
        state.agents_status["sentiment"] = "active"

    @staticmethod
    def _entity_aggregate_locked(state: SessionState) -> Dict[str, Any]:
        source = state.redaction_source
        pii = pii_summary_from_counts(state.pii_counts, source)
        return {
            "entities": {category: list(items) for category, items in state.entities.items()},
            "pii": pii,
            "redacted_text": None,
            "metadata": {
                "entity_count": sum(len(items) for items in state.entities.values()),
                "pii_count": pii["pii_count"],
                "redacted": True,
                "redaction_source": source,
                "segments_analyzed": len(state.segments),
                "analyzed_at": utc_now_iso(),
            },
        }

    async def process_transcript_chunk(
        self, owner: str, session_id: str, text: str, speaker: str = "unknown", is_final: bool = True
    ) -> Dict[str, Any]:
        """REST path: redact the chunk, record it, and (for final chunks) analyse it. Same keys as before."""
        segment = await self.ingest_text(owner, session_id, text=text, speaker=speaker, is_final=is_final)
        state = self.get_state(owner, session_id)
        outcome: Dict[str, Any] = {"sentiment": None, "entity_update": None, "errors": [], "agents_executed": []}
        if is_final:
            outcome = await self.analyze_segment(owner, session_id, segment)
        return {
            "session_id": session_id,
            "transcript_length": len(state.segments),
            "sentiment_updated": outcome["sentiment"] is not None,
            "entities_updated": outcome["entity_update"] is not None,
            "recommendations_updated": False,  # recommendations are explicit calls only
            "concurrent_pattern": True,
            "agents_executed": outcome["agents_executed"],
            "errors": outcome["errors"],
        }

    # ------------------------------------------------------------------------ sentiment (client text)
    async def analyze_sentiment_text(
        self, owner: str, session_id: Optional[str], text: str, speaker: Optional[str] = None
    ) -> Dict[str, Any]:
        """Redact client text server-side, analyse it and (when a session is given) record the result.

        With a session the analysis sees the last redacted segments held by the server as context; without one it is a
        one-off analysis of the redacted text. Client-supplied context is never used.
        """
        state = self.ensure_session(owner, session_id) if session_id else None
        if state is not None:
            self._require_open(state)
        else:
            self._clean_owner(owner)
        redacted = await self._runtime.pii.redact_text(self._bounded_text(text))
        if not redacted.text.strip():
            raise InvalidRequest("text_required")
        prior: List[RedactedSegment] = []
        if state is not None:
            async with state.lock:
                prior = list(state.segments[-3:])
        async with self._analysis_slots:
            result = await self._runtime.sentiment.analyze_investment_sentiment(
                redacted, state.session_id if state else None, speaker, {"conversation_history": prior}
            )
        if state is not None:
            async with state.lock:
                self._record_sentiment_locked(state, result)
        return result

    async def analyze_conversation(self, owner: str, segments: Any) -> Dict[str, Any]:
        """Sentiment progression across client-supplied segments (redacted first; per-segment sentiment is closed-vocab only)."""
        self._clean_owner(owner)
        items = [item for item in as_list(segments) if isinstance(item, dict)]
        if not items or len(items) > MAX_CLIENT_SEGMENTS:
            raise InvalidRequest("invalid_segments")
        self._check_total_chars(items)
        redacted = await self._runtime.pii.redact_segments(
            [{"text": item.get("text"), "speaker": item.get("speaker"), "timestamp": item.get("timestamp")} for item in items]
        )
        sentiments = [item.get("sentiment") for item in items]
        async with self._analysis_slots:
            flow = await self._runtime.sentiment.analyze_conversation_flow(redacted, sentiments)
        return {"flow_analysis": flow, "segments_analyzed": len(redacted)}

    async def check_compliance(self, owner: str, session_id: Optional[str], text: str) -> List[Dict[str, Any]]:
        """Compliance concerns in client text (redacted first). Recorded on the session when one is given."""
        state = self.ensure_session(owner, session_id) if session_id else None
        redacted = await self._runtime.pii.redact_text(self._bounded_text(text))
        if not redacted.text.strip():
            raise InvalidRequest("text_required")
        async with self._analysis_slots:
            concerns = await self._runtime.sentiment.detect_compliance_concerns(redacted)
        if state is not None:
            async with state.lock:
                _merge_flags(state.compliance_flags, concerns)
        return concerns

    def sentiment_history(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        history = list(state.sentiment_history)
        return {
            "session_id": state.session_id,
            "connected_at": state.created_at,
            "history": history,
            "last_analysis": as_dict(history[-1]).get("sentiment") if history else None,
        }

    def sentiment_session_summary(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        state = self.get_state(owner, session_id)
        return sentiment_summary(state.sentiment_history) if state.sentiment_history else None

    # ----------------------------------------------------------------------------------------- entities
    async def extract_entities_for_session(
        self, owner: str, session_id: str, text: str, redact_pii: bool = True
    ) -> Dict[str, Any]:
        """Entities + PII summary for client text (redacted server-side first); entities are merged into the session."""
        state = self.ensure_session(owner, session_id)
        self._require_open(state)
        redacted = await self._runtime.pii.redact_text(self._bounded_text(text))
        async with self._analysis_slots:
            result = await self._runtime.entity.extract_all(redacted, redact_pii=redact_pii)
        async with state.lock:
            merge_entities(state.entities, result.get("entities"))
            state.agents_status["entity_pii"] = "active"
        return result

    def entity_aggregate(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        """The session's cumulative entity/PII view, or ``None`` when nothing has been analysed yet."""
        state = self.get_state(owner, session_id)
        if not state.entities and not state.pii_counts and not state.segments:
            return None
        return self._entity_aggregate_locked(state)

    # ------------------------------------------------------------------------ session-less text tools
    async def redact_request_text(self, owner: str, text: Any) -> RedactedText:
        """Bound the client text and redact it with the managed service (``PiiRedactionDenied`` when it cannot be)."""
        self._clean_owner(owner)
        return await self._runtime.pii.redact_text(self._bounded_text(text))

    async def entities_from_text(self, owner: str, text: Any) -> Dict[str, Any]:
        """Entities from client text (redacted first). Nothing is stored."""
        redacted = await self.redact_request_text(owner, text)
        async with self._analysis_slots:
            return await self._runtime.entity.extract_entities(redacted)

    async def pii_summary_from_text(self, owner: str, text: Any) -> Dict[str, Any]:
        """PII types/counts/risk for client text from the managed service. No model, nothing stored, no raw value."""
        redacted = await self.redact_request_text(owner, text)
        return await self._runtime.entity.detect_pii(redacted)

    async def redact_client_text(
        self, owner: str, text: Any, replacement_patterns: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """Redacted rendition of client text (managed service). No model, nothing stored."""
        redacted = await self.redact_request_text(owner, text)
        return await self._runtime.entity.redact_pii(redacted, replacement_patterns)

    async def tickers_from_text(self, owner: str, text: Any) -> List[Dict[str, Any]]:
        """Heuristic ticker scan over redacted client text. No model, nothing stored."""
        redacted = await self.redact_request_text(owner, text)
        return await self._runtime.entity.extract_ticker_symbols(redacted)

    def list_entity_sessions(self, owner: str) -> List[Dict[str, Any]]:
        owner = self._clean_owner(owner)
        return [
            {"session_id": state.session_id, "entity_count": sum(len(v) for v in state.entities.values())}
            for state in self._sessions.values()
            if state.owner == owner and (state.entities or state.pii_counts)
        ]

    async def clear_entities(self, owner: str, session_id: str) -> None:
        state = self.get_state(owner, session_id)
        async with state.lock:
            state.entities.clear()
            state.pii_counts.clear()

    # ---------------------------------------------------------------------------- recommendations
    async def generate_recommendations(
        self, owner: str, session_id: str, context_text: Optional[str] = None
    ) -> Dict[str, Any]:
        """Draft recommendations from the **server-held confirmed profile** (abstains when it is missing/incomplete).

        ``context_text`` (client text) is only used when the session holds no transcript, and only after redaction. It
        can influence education/next-action guidance, never product selection.
        """
        state = self.ensure_session(owner, session_id)
        self._require_open(state)
        async with state.lock:
            segments = list(state.segments)
            profile = state.profile
            flags = [dict(flag) for flag in state.compliance_flags]
            state.agents_status["recommendations"] = "active"
        context: Any = segments or None
        if not segments and isinstance(context_text, str) and context_text.strip():
            context = await self._runtime.pii.redact_text(self._bounded_text(context_text))
        try:
            async with self._analysis_slots:
                result = await self._runtime.recommendation.generate_recommendations(
                    context, session_id=session_id, client_profile=profile, compliance_flags=flags
                )
        except BaseException:
            state.agents_status["recommendations"] = "error"
            raise
        async with state.lock:
            state.recommendations = result
            state.recommendation_history.append({"timestamp": utc_now_iso(), "recommendations": result})
            del state.recommendation_history[:-_MAX_RECOMMENDATION_HISTORY]
            state.agents_status["recommendations"] = "completed"
        return result

    def recommendation_history(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        history = list(state.recommendation_history)
        return {
            "session_id": state.session_id,
            "connected_at": state.created_at,
            "history": history,
            "last_update": history[-1]["timestamp"] if history else None,
        }

    def recommendation_session_summary(self, owner: str, session_id: str) -> Optional[Dict[str, Any]]:
        state = self.get_state(owner, session_id)
        history = state.recommendation_history
        if not history:
            return None
        products = education = high = 0
        confidences: List[float] = []
        for entry in history:
            result = as_dict(entry.get("recommendations"))
            items = [item for item in as_list(result.get("investment_recommendations")) if isinstance(item, dict)]
            products += len(items)
            education += len(as_list(result.get("education_recommendations")))
            high += sum(1 for item in items if str(item.get("priority", "")).lower() == "high")
            confidences += [c for c in (_number(item.get("confidence")) for item in items) if c is not None]
        return {
            "total_recommendation_sets": len(history),
            "total_recommendations": products + education,
            "product_recommendations": products,
            "education_recommendations": education,
            "high_priority_count": high,
            "average_confidence": _mean(confidences),
            "last_update": history[-1]["timestamp"],
        }

    # ---------------------------------------------------------------------------------------- summaries
    async def _state_with_segments(
        self, owner: str, session_id: str, client_segments: Any = None
    ) -> SessionState:
        """The session holding the transcript to summarise.

        Server-held segments always win. Only when the session holds none are client-supplied segments adopted - after
        server-side redaction (all-or-nothing) - so a client can never put unredacted text in front of a model.
        """
        state = self.ensure_session(owner, session_id)
        if state.segments:
            return state
        items = [item for item in as_list(client_segments) if isinstance(item, dict)]
        if not items:
            raise InvalidRequest("no_transcript")
        if len(items) > MAX_CLIENT_SEGMENTS:
            raise InvalidRequest("too_many_segments")
        self._check_total_chars(items)
        async with state.adopt_lock:  # concurrent requests must not adopt (and duplicate) the same client transcript
            if state.segments:
                return state
            redacted = await self._runtime.pii.redact_segments(
                [
                    {
                        "text": item.get("text"),
                        "speaker": item.get("speaker"),
                        "timestamp": item.get("timestamp"),
                        "confidence": item.get("confidence"),
                        "start_time": item.get("start_time"),
                        "end_time": item.get("end_time"),
                    }
                    for item in items
                ]
            )
            for segment in redacted:
                await self.ingest_segment(owner, session_id, segment)
        return state

    async def ensure_transcript(self, owner: str, session_id: str, client_segments: Any = None) -> int:
        """Make sure the session holds a (redacted) transcript, adopting ``client_segments`` once if it holds none.

        Returns the number of segments held. Raises ``InvalidRequest("no_transcript")`` when there is nothing to use.
        """
        state = await self._state_with_segments(owner, session_id, client_segments)
        return len(state.segments)

    def _check_total_chars(self, items: Sequence[Dict[str, Any]]) -> None:
        limit = int(self._runtime.settings.max_request_text_chars)
        total = sum(len(item.get("text")) for item in items if isinstance(item.get("text"), str))
        if total > limit:
            raise InvalidRequest("text_too_long")

    async def _summarise(self, state: SessionState, persona: str, summary_type: Optional[str]) -> Dict[str, Any]:
        async with state.lock:
            segments = list(state.segments)
            recommendations = state.recommendations
            aggregate = sentiment_summary(state.sentiment_history) if state.sentiment_history else None
        settings = self._runtime.settings
        async with self._analysis_slots:
            return await self._runtime.summary.generate_session_summary(
                segments,
                sentiment_data=aggregate,
                recommendations=recommendations,  # the agent only uses it when release_status == "approved"
                session_id=state.session_id,
                summary_type=summary_type or settings.default_summary_type,
                persona=persona,
            )

    @staticmethod
    def _clean_personas(personas: Any) -> List[str]:
        if personas is None:
            return list(DEFAULT_PERSONAS)
        chosen = [str(item).strip().lower() for item in as_list(personas)]
        if not chosen or any(item not in PERSONAS for item in chosen):
            raise InvalidRequest("unsupported_persona")
        return list(dict.fromkeys(chosen))

    async def generate_summary(
        self,
        owner: str,
        session_id: str,
        personas: Optional[Sequence[str]] = None,
        *,
        client_segments: Any = None,
        summary_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persona summaries of the redacted transcript -> ``{session_id, summaries: [..], personas: [..]}``."""
        chosen = self._clean_personas(personas)
        state = await self._state_with_segments(owner, session_id, client_segments)
        state.agents_status["summary"] = "active"
        try:
            results = await asyncio.gather(*(self._summarise(state, persona, summary_type) for persona in chosen))
        except BaseException:
            state.agents_status["summary"] = "error"
            raise
        async with state.lock:
            for persona, data in zip(chosen, results):
                state.summaries[persona] = data
            state.agents_status["summary"] = "completed"
        return {"session_id": state.session_id, "summaries": list(results), "personas": chosen}

    async def generate_single_summary(
        self,
        owner: str,
        session_id: str,
        *,
        client_segments: Any = None,
        summary_type: Optional[str] = None,
        persona: Optional[str] = None,
    ) -> Dict[str, Any]:
        chosen = self._clean_personas([persona or self._runtime.settings.default_summary_persona])[0]
        result = await self.generate_summary(
            owner, session_id, [chosen], client_segments=client_segments, summary_type=summary_type
        )
        return result["summaries"][0]

    async def generate_all_personas(
        self, owner: str, session_id: str, *, client_segments: Any = None
    ) -> Dict[str, Dict[str, Any]]:
        """All four persona summaries as ``{persona: summary}`` (the shape the UI consumes); persists best-effort."""
        result = await self.generate_summary(
            owner, session_id, list(PERSONAS), client_segments=client_segments
        )
        by_persona = dict(zip(result["personas"], result["summaries"]))
        await self.persist_session(owner, session_id)
        return by_persona

    async def extract_actions(
        self, owner: str, session_id: str, *, client_segments: Any = None
    ) -> List[Dict[str, Any]]:
        state = await self._state_with_segments(owner, session_id, client_segments)
        async with state.lock:
            segments = list(state.segments)
        async with self._analysis_slots:
            return await self._runtime.summary.extract_action_items(segments)

    def stored_summaries(self, owner: str, session_id: str) -> Dict[str, Dict[str, Any]]:
        return dict(self.get_state(owner, session_id).summaries)

    def list_summary_sessions(self, owner: str) -> List[Dict[str, Any]]:
        owner = self._clean_owner(owner)
        return [
            {"session_id": state.session_id, "personas": list(state.summaries)}
            for state in self._sessions.values()
            if state.owner == owner and state.summaries
        ]

    async def clear_summaries(self, owner: str, session_id: str) -> None:
        state = self.get_state(owner, session_id)
        async with state.lock:
            state.summaries.clear()

    # --------------------------------------------------------------------------------- end / persistence
    async def end_session(self, owner: str, session_id: str, auto_summary: bool = True) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        errors: List[Dict[str, str]] = []
        async with state.lock:
            if state.status != "ended":
                state.status = "ended"
                state.ended_at = utc_now_iso()
            has_transcript = bool(state.segments)
        settings = self._runtime.settings
        if auto_summary and settings.enable_auto_summarization and has_transcript:
            persona = settings.default_summary_persona if settings.default_summary_persona in PERSONAS else "advisor"
            try:
                await self.generate_summary(owner, session_id, [persona])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported as a code; the session still ends
                errors.append({"agent": "summary", "error": describe(exc).code})
        persisted = await self.persist_session(owner, session_id)
        result: Dict[str, Any] = {
            "session_id": state.session_id,
            "status": "ended",
            "ended_at": state.ended_at,
            "data": self._snapshot(state),
            "agents_status": dict(state.agents_status),
            "persisted": persisted,
        }
        if errors:
            result["errors"] = errors
        return result

    def _to_record(self, state: SessionState) -> AdvisorSession:
        """The persisted shape. Everything here is redacted-derived; the repository re-checks the redaction marker."""
        persisted_segments = state.segments[:MAX_PERSISTED_SEGMENTS]
        transcript = [segment.to_public_dict() | {"is_final": True} for segment in persisted_segments]
        summary = as_dict(state.summaries.get("advisor") or next(iter(state.summaries.values()), {}))
        aggregate = sentiment_summary(state.sentiment_history)
        latest = dict(state.sentiment) if state.sentiment else None
        confidences = [c for c in (_number(seg.confidence) for seg in state.segments) if c is not None]
        started = _parse_dt(state.started_at)
        ended = _parse_dt(state.ended_at)
        profile = state.profile
        return AdvisorSession(
            session_id=state.session_id,
            user_id=state.owner,
            created_at=_parse_dt(state.created_at) or datetime.now(timezone.utc),
            started_at=started,
            ended_at=ended,
            duration_seconds=(ended - started).total_seconds() if started and ended else None,
            status="completed" if state.status == "ended" else "active",
            transcript=transcript,
            total_words=sum(len(seg.text.text.split()) for seg in state.segments),
            exchange_count=len(state.segments),
            sentiment_data=({**latest, "session_summary": aggregate} if latest else None),
            recommendations=state.recommendations,
            entities=self._entity_aggregate_locked(state) if (state.entities or state.pii_counts) else None,
            summaries=dict(state.summaries) or None,
            client_profile=profile.model_dump(mode="json") if profile else None,
            investment_readiness_score=aggregate["average_investment_readiness"],
            risk_tolerance=profile.risk_tolerance if profile and profile.confirmed else None,
            key_topics=[
                str(topic["topic"])
                for topic in as_list(summary.get("topics_discussed"))
                if isinstance(topic, dict) and topic.get("topic")
            ][:20],
            key_phrases=[str(item)[:200] for item in as_list((latest or {}).get("key_phrases"))][:20],
            decisions_count=len(as_list(summary.get("decisions_made"))),
            action_items_count=len(as_list(summary.get("action_items"))),
            transcription_confidence=_mean(confidences),
            redaction={
                "managed_segments": sum(1 for seg in state.segments if seg.text.source == SOURCE_MANAGED),
                "local_dev_segments": sum(1 for seg in state.segments if seg.text.source == SOURCE_LOCAL_DEV),
                "quarantined_segments": state.quarantined,
                "transcript_truncated": len(state.segments) > MAX_PERSISTED_SEGMENTS,
            },
        )

    async def persist_session(self, owner: str, session_id: str) -> bool:
        """Persist the redacted session to the owner-scoped repository. Failure is logged (codes only) and reported."""
        state = self.get_state(owner, session_id)
        repository = self._runtime.repository
        if repository is None:
            logger.warning("advisor.persist_skipped", reason="persistence_not_configured", session_id=state.session_id)
            return False
        async with state.lock:
            record = self._to_record(state)
        try:
            await repository.save_session(record)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never echo the message (it can carry document content)
            logger.error("advisor.persist_failed", session_id=state.session_id, error_type=type(exc).__name__)
            return False
        state.persisted = True
        logger.info("advisor.persisted", session_id=state.session_id, segments=len(record.transcript))
        return True

    # -------------------------------------------------------------------------------------- read models
    def _snapshot(self, state: SessionState) -> Dict[str, Any]:
        return {
            "transcript": [segment.to_public_dict() | {"is_final": True} for segment in state.segments],
            "sentiment": state.sentiment,
            "sentiment_summary": sentiment_summary(state.sentiment_history) if state.sentiment_history else None,
            "recommendations": state.recommendations,
            "entities": self._entity_aggregate_locked(state) if (state.entities or state.pii_counts) else None,
            "summary": dict(state.summaries) or None,
            "client_profile": state.profile.model_dump(mode="json") if state.profile else None,
        }

    async def get_session(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        return {
            "session_id": state.session_id,
            "status": state.status,
            "workflow_type": state.workflow_type,
            "created_at": state.created_at,
            "started_at": state.started_at,
            "ended_at": state.ended_at,
            "agents_status": dict(state.agents_status),
            "data": self._snapshot(state),
        }

    async def get_session_status(self, owner: str, session_id: str) -> Dict[str, Any]:
        state = self.get_state(owner, session_id)
        return {
            "session_id": state.session_id,
            "status": state.status,
            "workflow_type": state.workflow_type,
            "agents_status": dict(state.agents_status),
            "data_summary": {
                "transcript_chunks": len(state.segments),
                "has_sentiment": state.sentiment is not None,
                "recommendations_count": len(
                    as_list(as_dict(state.recommendations).get("investment_recommendations"))
                ),
                "has_entities": bool(state.entities),
                "has_summary": bool(state.summaries),
                "quarantined_segments": state.quarantined,
            },
            "created_at": state.created_at,
            "started_at": state.started_at,
            "ended_at": state.ended_at,
        }

    async def list_sessions(self, owner: str) -> List[Dict[str, Any]]:
        owner = self._clean_owner(owner)
        return [
            {
                "session_id": state.session_id,
                "status": state.status,
                "workflow_type": state.workflow_type,
                "created_at": state.created_at,
                "started_at": state.started_at,
                "ended_at": state.ended_at,
                "transcript_chunks": len(state.segments),
            }
            for state in self._sessions.values()
            if state.owner == owner
        ]

    def discard(self, owner: str, session_id: str) -> bool:
        """Drop the caller's in-memory session (never touches persisted history)."""
        state = self.find_state(owner, session_id)
        if state is None:
            return False
        self._sessions.pop(state.session_id, None)
        return True


# ------------------------------------------------------------------------------------------ process holder
_service: Optional[OrchestrationService] = None


def set_service(service: Optional[OrchestrationService]) -> None:
    """Install (or clear) the process-wide service. Called from the lifespan and from tests."""
    global _service
    _service = service


def peek_service() -> Optional[OrchestrationService]:
    return _service


def get_service() -> OrchestrationService:
    """FastAPI dependency: the shared service, or an explicit 503 while the application is not ready."""
    if _service is None:
        raise HTTPException(status_code=503, detail={"error": "service_not_ready"})
    return _service


__all__ = [
    "DEFAULT_WORKFLOW",
    "MAX_SEGMENTS_PER_SESSION",
    "MAX_SESSIONS",
    "OrchestrationService",
    "SessionState",
    "get_service",
    "merge_entities",
    "peek_service",
    "sentiment_summary",
    "set_service",
]
