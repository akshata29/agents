"""Recommendation endpoints (REST + WebSocket) - drafts for the advisor, never client-facing releases.

RAI / privacy contract (P02-T04; a durable approval and audit graph is a later phase, so this stays fail-closed):

* Product selection is bound **solely** to the advisor-confirmed structured profile held by the server
  (``PUT /orchestration/sessions/{id}/profile``). Sentiment, "investment readiness", emotions and tone are never an
  input. A missing / unconfirmed / incomplete profile makes the agent **abstain and list the missing facts**.
* Client-supplied ``sentiment_data`` / ``client_profile`` / ``context`` are ignored: an unverified request body cannot
  change what is recommended. Text (``text`` / ``conversation_context``) is untrusted raw text: it is redacted
  server-side first and only used for education / conversation guidance when the session holds no transcript.
* Results are **drafts** (``release_status = draft_pending_approval`` in compliance mode, ``released_to_client = false``).
  There is no release endpoint here and recommendations are generated only on explicit request (no word-count trigger).
* Everything is bound to the authenticated principal's session (403/404 for other owners' sessions).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Body, Depends, Query, WebSocket
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require_user
from ..errors import InvalidRequest, http_errors
from ..services.orchestration_service import OrchestrationService, get_service
from ..ws_support import Reply, SessionSocketRegistry, now_iso, plain_error, serve_socket

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/recommendations", tags=["recommendations"], dependencies=[Depends(require_user)])

_TEXT_FIELD_MAX = 2_000_000
_MAX_PRIORITIZE_ITEMS = 200


class RecommendationWebSocketManager(SessionSocketRegistry):
    """Live recommendation sockets, one per session. History lives in the session state of the service."""

    def __init__(self) -> None:
        super().__init__("recommendations")

    async def send_recommendations(self, session_id: str, recommendations: Dict[str, Any]) -> bool:
        """Push one recommendation draft to the session's socket (no-op when none is connected)."""
        return await self.send(
            session_id, {"type": "recommendations_update", "timestamp": now_iso(), "data": recommendations}
        )

    async def send_error(self, session_id: str, error_message: str) -> bool:
        return await self.send(session_id, plain_error("recommendation_error", error_message))


# Global manager instance
recommendation_ws_manager = RecommendationWebSocketManager()


# ------------------------------------------------------------------------------------------------ WebSocket
@router.websocket("/ws/{session_id}")
async def recommendation_websocket(websocket: WebSocket, session_id: str, owner: str = Depends(require_user)) -> None:
    """Draft recommendations for the caller's own session.

    Client sends ``{"type": "generate", "conversation_context": "optional text"}`` (any ``sentiment_data`` /
    ``client_profile`` is ignored), ``{"type": "get_history"}`` or ``{"type": "ping"}``.
    Server sends ``recommendations_update`` (``data`` = draft or abstention), ``history``, ``pong`` and content-free
    ``error`` events.
    """

    async def handle(service: OrchestrationService, message: Dict[str, Any], reply: Reply) -> None:
        kind = message.get("type")
        if kind == "generate":
            context = message.get("conversation_context")
            result = await service.generate_recommendations(
                owner, session_id, context if isinstance(context, str) else None
            )
            await reply({"type": "recommendations_update", "timestamp": now_iso(), "data": result})
        elif kind == "get_history":
            history = service.recommendation_history(owner, session_id)["history"]
            await reply({"type": "history", "data": history})
        elif kind == "ping":
            await reply({"type": "pong", "timestamp": now_iso()})
        else:
            await reply(plain_error("unknown_message_type", "Unknown message type"))

    await serve_socket(websocket, recommendation_ws_manager, session_id, owner, handle)


# ----------------------------------------------------------------------------------------------------- REST
class GenerateRequest(BaseModel):
    """Body of the generate endpoints. Unknown fields (``sentiment_data``, ``client_profile`` ...) are ignored."""

    model_config = ConfigDict(extra="ignore")

    session_id: Optional[str] = Field(default=None, max_length=128)
    text: Optional[str] = Field(default=None, max_length=_TEXT_FIELD_MAX)
    conversation_context: Optional[str] = Field(default=None, max_length=_TEXT_FIELD_MAX)

    def context_text(self) -> Optional[str]:
        return self.conversation_context if self.conversation_context else self.text


@router.post("/generate/{session_id}")
async def generate_session_recommendations(
    session_id: str,
    request: Optional[GenerateRequest] = Body(default=None),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Draft recommendations for the caller's session from its confirmed profile (abstains when incomplete)."""
    with http_errors("recommendations.generate_failed"):
        context = request.context_text() if request else None
        result = await service.generate_recommendations(owner, session_id, context)
        return {"status": "success", "recommendations": result}


@router.post("/generate")
async def generate_recommendations(
    request: GenerateRequest,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Same as ``/generate/{session_id}`` with the session id in the body (required: the profile is session state)."""
    with http_errors("recommendations.generate_failed"):
        if not request.session_id:
            raise InvalidRequest("session_required")
        result = await service.generate_recommendations(owner, request.session_id, request.context_text())
        return {"status": "success", "recommendations": result}


@router.post("/prioritize")
async def prioritize_recommendations(
    recommendations: List[Dict[str, Any]] = Body(...),
    max_count: int = Query(default=5, ge=1, le=50),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Order recommendation items by priority then stated confidence (pure sort; no model call, nothing stored)."""
    with http_errors("recommendations.prioritize_failed"):
        if not recommendations:
            raise InvalidRequest("no_recommendations")
        if len(recommendations) > _MAX_PRIORITIZE_ITEMS:
            raise InvalidRequest("too_many_recommendations")
        prioritized = await service.runtime.recommendation.prioritize_recommendations(
            recommendations, max_count=max_count
        )
        return {
            "status": "success",
            "original_count": len(recommendations),
            "prioritized_count": len(prioritized),
            "recommendations": prioritized,
        }


@router.get("/session/{session_id}/history")
async def get_recommendation_history(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Recommendation drafts generated for the caller's own session."""
    with http_errors("recommendations.history_failed"):
        return {"status": "success", **service.recommendation_history(owner, session_id)}


@router.get("/session/{session_id}/summary")
async def get_recommendation_summary(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Aggregated recommendation counts of the caller's own session."""
    with http_errors("recommendations.summary_failed"):
        summary = service.recommendation_session_summary(owner, session_id)
        if summary is None:
            return {"status": "success", "session_id": session_id, "message": "No recommendation history available"}
        return {"status": "success", "session_id": session_id, "summary": summary}


@router.get("/capabilities")
async def get_capabilities(service: OrchestrationService = Depends(get_service)) -> Dict[str, Any]:
    """Static description of the recommendation agent (no session data)."""
    with http_errors("recommendations.capabilities_failed"):
        return service.runtime.recommendation.get_capabilities()


__all__ = [
    "RecommendationWebSocketManager",
    "generate_recommendations",
    "generate_session_recommendations",
    "prioritize_recommendations",
    "recommendation_ws_manager",
    "router",
]
