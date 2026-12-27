"""Sentiment endpoints (REST + WebSocket) for the advisor coaching view.

Privacy / RAI order (P02-T04):

* Text sent by a client is **untrusted raw text**. It is redacted server-side by the managed Azure AI Language PII
  service *before* the sentiment model sees it; when redaction is unavailable the request is denied
  (``503 pii_redaction_unavailable``, quarantined) and nothing is analysed or stored.
* Prior-conversation context comes from the server-held, redacted session transcript only - client-supplied ``context``
  and per-segment results are never used as model input.
* Sentiment, emotions and "investment readiness" are **advisor coaching context only** (see ``not_for_suitability`` in
  every result). They never select or filter recommendations.
* Everything is bound to the authenticated principal's session (JWT identity; 403/404 for other owners' sessions).

Text is accepted in JSON bodies only (never query strings, which end up in access logs).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Body, Depends, WebSocket
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require_user
from ..errors import http_errors
from ..services.orchestration_service import OrchestrationService, get_service
from ..ws_support import Reply, SessionSocketRegistry, now_iso, plain_error, serve_socket

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/sentiment", tags=["sentiment"], dependencies=[Depends(require_user)])

#: Hard ceiling for the request model; the effective limit is ``settings.max_request_text_chars`` (enforced server-side).
_TEXT_FIELD_MAX = 2_000_000


class SentimentWebSocketManager(SessionSocketRegistry):
    """Live sentiment sockets, one per session. History lives in the session state of the orchestration service."""

    def __init__(self) -> None:
        super().__init__("sentiment")

    async def send_sentiment_update(self, session_id: str, sentiment_data: Dict[str, Any]) -> bool:
        """Push one analysis result to the session's socket (no-op when none is connected)."""
        return await self.send(
            session_id, {"type": "sentiment_update", "timestamp": now_iso(), "data": sentiment_data}
        )

    async def send_error(self, session_id: str, error_message: str) -> bool:
        return await self.send(session_id, plain_error("sentiment_error", error_message))


# Global manager instance
sentiment_ws_manager = SentimentWebSocketManager()


# ------------------------------------------------------------------------------------------------ WebSocket
@router.websocket("/ws/{session_id}")
async def sentiment_websocket(websocket: WebSocket, session_id: str, owner: str = Depends(require_user)) -> None:
    """Live sentiment updates for the caller's own session.

    Client sends ``{"type": "analyze", "text": "...", "speaker": "advisor|client"}`` (``context`` is ignored: the server
    uses its own redacted transcript), ``{"type": "get_history"}`` or ``{"type": "ping"}``.
    Server sends ``sentiment_update`` (``data`` = analysis), ``history``, ``pong`` and content-free ``error`` events.
    """

    async def handle(service: OrchestrationService, message: Dict[str, Any], reply: Reply) -> None:
        kind = message.get("type")
        if kind == "analyze":
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                await reply(plain_error("text_required", "No text provided for sentiment analysis"))
                return
            speaker = message.get("speaker")
            result = await service.analyze_sentiment_text(
                owner, session_id, text, speaker if isinstance(speaker, str) else None
            )
            await reply({"type": "sentiment_update", "timestamp": now_iso(), "data": result})
        elif kind == "get_history":
            history = service.sentiment_history(owner, session_id)["history"]
            await reply({"type": "history", "data": history})
        elif kind == "ping":
            await reply({"type": "pong", "timestamp": now_iso()})
        else:
            await reply(plain_error("unknown_message_type", "Unknown message type"))

    await serve_socket(websocket, sentiment_ws_manager, session_id, owner, handle)


# ----------------------------------------------------------------------------------------------------- REST
class AnalyzeRequest(BaseModel):
    """Body of ``POST /sentiment/analyze``."""

    model_config = ConfigDict(extra="ignore")

    text: str = Field(..., min_length=1, max_length=_TEXT_FIELD_MAX)
    speaker: Optional[str] = Field(default=None, max_length=32)
    session_id: Optional[str] = Field(default=None, max_length=128)


class ComplianceCheckRequest(BaseModel):
    """Body of ``POST /sentiment/compliance/check``."""

    model_config = ConfigDict(extra="ignore")

    text: str = Field(..., min_length=1, max_length=_TEXT_FIELD_MAX)
    session_id: Optional[str] = Field(default=None, max_length=128)


@router.post("/analyze")
async def analyze_text_sentiment(
    request: AnalyzeRequest,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """One-off sentiment analysis of text (redacted first). With ``session_id`` the result joins that session."""
    with http_errors("sentiment.analyze_failed"):
        result = await service.analyze_sentiment_text(owner, request.session_id, request.text, request.speaker)
        return {"status": "success", "sentiment": result}


@router.post("/conversation/analyze")
async def analyze_conversation_flow(
    segments: List[Dict[str, Any]] = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Sentiment progression across segments ``[{text, speaker, timestamp, sentiment?}]`` (text redacted first)."""
    with http_errors("sentiment.conversation_failed"):
        outcome = await service.analyze_conversation(owner, segments)
        return {
            "status": "success",
            "flow_analysis": outcome["flow_analysis"],
            "segments_analyzed": outcome["segments_analyzed"],
        }


@router.post("/compliance/check")
async def check_compliance(
    request: ComplianceCheckRequest,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Potential compliance concerns in the text (redacted first), with severities. Advisory, not a determination."""
    with http_errors("sentiment.compliance_failed"):
        concerns = await service.check_compliance(owner, request.session_id, request.text)
        return {
            "status": "success",
            "concerns": concerns,
            "requires_review": any(str(item.get("severity", "")).lower() in ("critical", "high") for item in concerns),
        }


@router.get("/session/{session_id}/history")
async def get_sentiment_history(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Sentiment analysis history of the caller's own session."""
    with http_errors("sentiment.history_failed"):
        return {"status": "success", **service.sentiment_history(owner, session_id)}


@router.get("/session/{session_id}/summary")
async def get_sentiment_summary(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Aggregated sentiment metrics of the caller's own session (coaching context, not a suitability assessment)."""
    with http_errors("sentiment.summary_failed"):
        history = service.sentiment_history(owner, session_id)
        summary = service.sentiment_session_summary(owner, session_id)
        if summary is None:
            return {"status": "success", "session_id": history["session_id"], "message": "No sentiment history available"}
        summary = {**summary, "last_analysis": history["last_analysis"]}
        return {"status": "success", "session_id": history["session_id"], "summary": summary}


@router.get("/capabilities")
async def get_capabilities(service: OrchestrationService = Depends(get_service)) -> Dict[str, Any]:
    """Static description of what the sentiment agent can do (no session data)."""
    with http_errors("sentiment.capabilities_failed"):
        return service.runtime.sentiment.get_capabilities()


__all__ = [
    "SentimentWebSocketManager",
    "analyze_conversation_flow",
    "analyze_text_sentiment",
    "check_compliance",
    "router",
    "sentiment_ws_manager",
]
