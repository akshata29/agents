"""Summary endpoints (REST + WebSocket): persona summaries and action items from the **redacted** session transcript.

* Summaries are built from the transcript the server already holds for the caller's session (Speech -> managed PII
  redaction -> text). A client may send ``transcript_segments`` only as a fallback when the server holds none; those are
  redacted server-side first (denied with 503 ``pii_redaction_unavailable`` when the managed service is unavailable).
* Client-supplied ``sentiment_data`` / ``recommendations`` are ignored: model input is server-held, redacted-derived
  state only. Recommendation drafts are included only after approval (a later phase), never as drafts.
* Summaries are AI-generated drafts for human review (``metadata.human_review_required``), not records of advice.
* Everything is bound to the authenticated principal's session (403/404 for other owners' sessions).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Body, Depends, Query, WebSocket
from pydantic import BaseModel, ConfigDict, Field

from ..agents.summarization_agent import PERSONAS
from ..auth import require_user
from ..errors import SessionNotFound, http_errors
from ..services.orchestration_service import OrchestrationService, get_service
from ..ws_support import Responder, SessionSocketRegistry, error_event, now_iso, plain_error, serve_socket

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/summary", tags=["summary"], dependencies=[Depends(require_user)])


class SummaryWebSocketManager(SessionSocketRegistry):
    """Live summary sockets, one per session. Summaries themselves live in the session state of the service."""

    def __init__(self) -> None:
        super().__init__("summary")

    async def send_summary_update(self, session_id: str, message: Dict[str, Any]) -> bool:
        """Push a summary event to the session's socket (no-op when none is connected)."""
        return await self.send(session_id, message)


# Global manager instance
ws_manager = SummaryWebSocketManager()


class TranscriptRequest(BaseModel):
    """Request bodies of the summary endpoints. Unknown fields (``sentiment_data``, ``recommendations`` ...) are ignored."""

    model_config = ConfigDict(extra="ignore")

    transcript_segments: List[Dict[str, Any]] = Field(default_factory=list, max_length=500)
    summary_type: Optional[str] = Field(default=None, max_length=32)
    persona: Optional[str] = Field(default=None, max_length=32)


def _segments(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = message.get("transcript_segments")
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _text(value: Any, default: Optional[str] = None) -> Optional[str]:
    return value if isinstance(value, str) and value else default


async def _stream_summary(
    service: OrchestrationService,
    reply: Responder,
    owner: str,
    session_id: str,
    persona: str,
    summary_type: Optional[str],
) -> None:
    """One persona summary of the (already held) transcript, with the started / completed / error events."""
    await reply(
        {
            "type": "summary_started",
            "session_id": session_id,
            "summary_type": summary_type or service.runtime.settings.default_summary_type,
            "persona": persona,
            "timestamp": now_iso(),
        }
    )
    try:
        summary = await service.generate_single_summary(
            owner, session_id, summary_type=summary_type, persona=persona
        )
    except Exception as exc:  # noqa: BLE001 - reported as a content-free code
        event = error_event(exc, log_event="summary.ws_generate_failed")
        event.update({"type": "summary_error", "session_id": session_id, "persona": persona})
        await reply(event)
        return
    await reply(
        {
            "type": "summary_completed",
            "session_id": session_id,
            "persona": persona,
            "summary": summary,
            "timestamp": now_iso(),
        }
    )


# ------------------------------------------------------------------------------------------------ WebSocket
@router.websocket("/ws/{session_id}")
async def summary_websocket(websocket: WebSocket, session_id: str, owner: str = Depends(require_user)) -> None:
    """Summaries for the caller's own session.

    Client sends ``{"action": "generate_summary", "summary_type": "detailed", "persona": "advisor"}``,
    ``{"action": "generate_all_personas"}`` or ``{"action": "extract_actions"}``; ``transcript_segments`` is only used
    when the server holds no transcript for the session (and is redacted first). ``sentiment_data`` and
    ``recommendations`` are ignored.
    Server sends ``summary_started``, ``summary_completed`` (``persona``, ``summary``), ``summary_error``,
    ``action_items_extracted`` and content-free ``error`` events.
    """

    async def handle(service: OrchestrationService, message: Dict[str, Any], reply: Responder) -> None:
        action = message.get("action")
        if action in ("generate_summary", "generate_all_personas", "extract_actions"):
            # Adopt a client transcript at most once, before any concurrent work starts (denied without managed redaction).
            await service.ensure_transcript(owner, session_id, _segments(message))
        if action == "generate_summary":
            persona = _text(message.get("persona"), service.runtime.settings.default_summary_persona) or "advisor"
            summary_type = _text(message.get("summary_type"))
            reply.spawn(_stream_summary(service, reply, owner, session_id, persona, summary_type))
        elif action == "generate_all_personas":
            for persona in PERSONAS:
                reply.spawn(_stream_summary(service, reply, owner, session_id, persona, "detailed"))
        elif action == "extract_actions":

            async def extract() -> None:
                try:
                    items = await service.extract_actions(owner, session_id)
                except Exception as exc:  # noqa: BLE001 - reported as a content-free code
                    await reply(error_event(exc, log_event="summary.ws_actions_failed"))
                    return
                await reply(
                    {
                        "type": "action_items_extracted",
                        "session_id": session_id,
                        "action_items": items,
                        "timestamp": now_iso(),
                    }
                )

            reply.spawn(extract())
        else:
            await reply(plain_error("unknown_action", "Unknown action"))

    await serve_socket(websocket, ws_manager, session_id, owner, handle)


# ----------------------------------------------------------------------------------------------------- REST
@router.post("/generate/{session_id}")
async def generate_summary(
    session_id: str,
    request: TranscriptRequest = Body(default_factory=TranscriptRequest),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """One persona summary of the caller's session."""
    with http_errors("summary.generate_failed"):
        return await service.generate_single_summary(
            owner,
            session_id,
            client_segments=request.transcript_segments,
            summary_type=request.summary_type,
            persona=request.persona,
        )


@router.post("/generate-all-personas/{session_id}")
async def generate_all_persona_summaries(
    session_id: str,
    request: TranscriptRequest = Body(default_factory=TranscriptRequest),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Dict[str, Any]]:
    """Summaries for every persona (``{advisor, compliance, client, general}``); the redacted session is then saved."""
    with http_errors("summary.generate_all_failed"):
        return await service.generate_all_personas(owner, session_id, client_segments=request.transcript_segments)


@router.post("/extract-actions/{session_id}")
async def extract_action_items_endpoint(
    session_id: str,
    request: TranscriptRequest = Body(default_factory=TranscriptRequest),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Action items from the caller's session transcript."""
    with http_errors("summary.actions_failed"):
        items = await service.extract_actions(owner, session_id, client_segments=request.transcript_segments)
        return {"action_items": items}


@router.get("/session/{session_id}")
async def get_session_summaries(
    session_id: str,
    persona: Optional[str] = Query(None, description="Filter by persona"),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Stored summaries of the caller's session, optionally one persona."""
    with http_errors("summary.read_failed"):
        summaries = service.stored_summaries(owner, session_id)
        if not summaries:
            raise SessionNotFound("no_summaries")
        if persona:
            if persona not in summaries:
                raise SessionNotFound("persona_not_found")
            return summaries[persona]
        return summaries


@router.get("/session/{session_id}/personas/{persona}")
async def get_persona_summary(
    session_id: str,
    persona: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Stored summary of one persona."""
    with http_errors("summary.read_failed"):
        summaries = service.stored_summaries(owner, session_id)
        if persona not in summaries:
            raise SessionNotFound("persona_not_found")
        return summaries[persona]


@router.get("/sessions")
async def list_sessions(
    owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The caller's sessions that hold summaries."""
    with http_errors("summary.list_failed"):
        sessions = [item["session_id"] for item in service.list_summary_sessions(owner)]
        return {"sessions": sessions, "count": len(sessions)}


@router.delete("/session/{session_id}")
async def delete_session_summaries(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, str]:
    """Delete the stored summaries of the caller's session (the persisted history record is unaffected)."""
    with http_errors("summary.delete_failed"):
        if not service.stored_summaries(owner, session_id):
            raise SessionNotFound("no_summaries")
        await service.clear_summaries(owner, session_id)
        return {"message": f"Summaries deleted for session {session_id}"}


@router.get("/capabilities")
async def get_capabilities(service: OrchestrationService = Depends(get_service)) -> Dict[str, Any]:
    """Static description of the summarization agent (no session data)."""
    with http_errors("summary.capabilities_failed"):
        return service.runtime.summary.get_capabilities()


@router.get("/health")
async def health_check(
    owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Liveness plus the caller's own counters (no other users' activity is visible)."""
    with http_errors("summary.health_failed"):
        return {
            "status": "healthy",
            "agent": "investment_summarization",
            "model_ready": service.runtime.llm is not None,
            "active_connections": len(ws_manager.active_connections),
            "stored_sessions": len(service.list_summary_sessions(owner)),
            "timestamp": now_iso(),
        }


__all__ = [
    "SummaryWebSocketManager",
    "delete_session_summaries",
    "extract_action_items_endpoint",
    "generate_all_persona_summaries",
    "generate_summary",
    "get_persona_summary",
    "get_session_summaries",
    "list_sessions",
    "router",
    "ws_manager",
]
