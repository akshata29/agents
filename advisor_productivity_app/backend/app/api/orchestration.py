"""Orchestration endpoints: one owner-bound entry point for the advisor session workflow.

The data order is fixed by the service and cannot be bypassed from here::

    Speech (live capture / upload)  ->  managed Azure AI Language PII redaction  ->  redacted text only
        ->  sentiment / entity / summary agents (and, on explicit request, recommendation drafts)

* Every route is bound to the authenticated principal (shared JWT validation). Other owners' sessions are refused.
* Text posted to ``/sessions/{id}/transcript`` is redacted server-side before it is stored or analysed.
* Recommendation drafts are bound to the **advisor-confirmed structured profile** (``PUT /sessions/{id}/profile``) and
  abstain (listing the missing facts) when it is missing or incomplete. They are never released to the client from
  here: release stays ``draft_pending_approval`` until the durable approval workflow (a later phase) exists.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require_user
from ..errors import InvalidRequest, http_errors
from ..models.profile_models import ConfirmedClientProfile
from ..services.orchestration_service import DEFAULT_WORKFLOW, OrchestrationService, get_service, set_service

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/orchestration", tags=["orchestration"], dependencies=[Depends(require_user)])

_MAX_TEXT_CHARS = 2_000_000  # absolute schema bound; the configured ``MAX_REQUEST_TEXT_CHARS`` is enforced by the service


def set_orchestration_service(service: Optional[OrchestrationService]) -> None:
    """Install the process-wide service (kept for callers of the previous API; the lifespan uses ``set_service``)."""
    set_service(service)


def get_orchestration_service() -> OrchestrationService:
    """The process-wide service, or an explicit 503 while the application is not ready."""
    return get_service()


class CreateSessionRequest(BaseModel):
    """``POST /sessions``. The owner is the authenticated principal - never a field of the body."""

    model_config = ConfigDict(extra="ignore")

    session_id: Optional[str] = Field(default=None, max_length=128)
    workflow_type: str = Field(default=DEFAULT_WORKFLOW, max_length=64)
    config: Optional[Dict[str, Any]] = None


class TranscriptChunkRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(default="", max_length=_MAX_TEXT_CHARS)
    speaker: Optional[str] = Field(default=None, max_length=32)
    is_final: bool = False


class SummaryRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    personas: Optional[List[str]] = Field(default=None, max_length=8)


class EndSessionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    auto_summary: bool = True


@router.post("/sessions")
async def create_session(
    request: CreateSessionRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Create a session (``{session_id, status, workflow_type, created_at}`` plus the fixed data-order plan)."""
    with http_errors("orchestration.create_failed"):
        if not request.session_id:
            raise InvalidRequest("session_id_required")
        return await service.create_session(owner, request.session_id, request.workflow_type, request.config)


@router.post("/sessions/{session_id}/start")
async def start_session(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Mark the session active."""
    with http_errors("orchestration.start_failed"):
        return await service.start_session(owner, session_id)


@router.put("/sessions/{session_id}/profile")
async def set_client_profile(
    session_id: str,
    profile: ConfirmedClientProfile = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Record the advisor-confirmed structured financial profile the recommendation drafts are bound to.

    Only the five structured attributes are accepted (free text is rejected). Provenance (who confirmed it and when) is
    stamped by the server from the authenticated principal; ``confirmed`` must be ``true`` for the profile to be used.
    """
    with http_errors("orchestration.profile_failed"):
        return await service.set_profile(owner, session_id, profile)


@router.get("/sessions/{session_id}/profile")
async def get_client_profile(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The profile held for the session, with the facts still missing."""
    with http_errors("orchestration.profile_failed"):
        return service.get_profile(owner, session_id)


@router.post("/sessions/{session_id}/transcript")
async def process_transcript(
    session_id: str,
    request: TranscriptChunkRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Redact a transcript chunk (managed service), record it and - for final chunks - analyse it."""
    with http_errors("orchestration.transcript_failed"):
        return await service.process_transcript_chunk(
            owner, session_id, request.text, request.speaker or "unknown", request.is_final
        )


@router.post("/sessions/{session_id}/recommendations")
async def generate_recommendations(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Draft recommendations bound to the confirmed profile (abstains, listing missing facts, without one)."""
    with http_errors("orchestration.recommendations_failed"):
        result = await service.generate_recommendations(owner, session_id)
        items = result.get("investment_recommendations")
        return {
            "session_id": session_id,
            "recommendations": result,
            "count": len(items) if isinstance(items, list) else 0,
        }


@router.post("/sessions/{session_id}/summary")
async def generate_summary(
    session_id: str,
    request: SummaryRequest = Body(default_factory=SummaryRequest),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Persona summaries of the redacted transcript held for the session."""
    with http_errors("orchestration.summary_failed"):
        return await service.generate_summary(owner, session_id, request.personas)


@router.post("/sessions/{session_id}/end")
async def end_session(
    session_id: str,
    request: EndSessionRequest = Body(default_factory=EndSessionRequest),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """End the session (optionally summarising it) and persist the redacted record to the owner's history."""
    with http_errors("orchestration.end_failed"):
        return await service.end_session(owner, session_id, request.auto_summary)


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The session's current (redacted) data."""
    with http_errors("orchestration.read_failed"):
        return await service.get_session(owner, session_id)


@router.get("/sessions/{session_id}/status")
async def get_session_status(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Agent statuses and data counters."""
    with http_errors("orchestration.status_failed"):
        return await service.get_session_status(owner, session_id)


@router.get("/sessions")
async def list_sessions(
    owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The caller's live sessions."""
    with http_errors("orchestration.list_failed"):
        sessions = await service.list_sessions(owner)
        return {"sessions": sessions, "count": len(sessions)}


@router.get("/health")
async def health_check(service: OrchestrationService = Depends(get_service)) -> Dict[str, Any]:
    """Liveness plus content-free readiness (model / PII redaction / speech / persistence / compliance flags)."""
    with http_errors("orchestration.health_failed"):
        return {
            "status": "healthy",
            "service": "orchestration_service",
            "agents": [
                "speech_transcription_agent",
                "sentiment_analysis_agent",
                "recommendation_engine_agent",
                "summarization_agent",
                "entity_pii_agent",
                "planner_agent",
            ],
            "readiness": service.runtime.status(),
        }


__all__ = [
    "CreateSessionRequest",
    "EndSessionRequest",
    "SummaryRequest",
    "TranscriptChunkRequest",
    "create_session",
    "end_session",
    "generate_recommendations",
    "generate_summary",
    "get_client_profile",
    "get_orchestration_service",
    "get_session",
    "get_session_status",
    "health_check",
    "list_sessions",
    "process_transcript",
    "router",
    "set_client_profile",
    "set_orchestration_service",
    "start_session",
]
