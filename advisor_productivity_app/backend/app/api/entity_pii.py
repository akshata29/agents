"""Entity & PII endpoints (REST + WebSocket).

* PII detection and redaction are done by the **managed Azure AI Language service** (keyless Entra credential) plus the
  deterministic validators - no LLM is involved, and only counts / types / risk levels / redacted text are returned.
  Never the original text, never a raw PII value, never a value map.
* Investment-entity extraction is a model call that receives **redacted text only**. Client-supplied text is redacted by
  the managed service first; when it cannot be (service unavailable / error / timeout) the request is denied with 503
  ``pii_redaction_unavailable`` and the text is not forwarded anywhere.
* Session routes are bound to the authenticated principal's session; session-less routes store nothing.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import structlog
from fastapi import APIRouter, Body, Depends, WebSocket
from pydantic import BaseModel, ConfigDict, Field

from ..auth import require_user
from ..errors import SessionNotFound, http_errors
from ..services.orchestration_service import OrchestrationService, get_service
from ..ws_support import Responder, SessionSocketRegistry, error_event, now_iso, plain_error, serve_socket

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/entity-pii", tags=["entity-pii"], dependencies=[Depends(require_user)])

_MAX_TEXT_CHARS = 2_000_000  # absolute schema bound; the configured ``MAX_REQUEST_TEXT_CHARS`` is enforced by the service


class EntityPIIWebSocketManager(SessionSocketRegistry):
    """Live entity/PII sockets, one per session. The live pipeline pushes results through :meth:`send_entity_update`."""

    def __init__(self) -> None:
        super().__init__("entity_pii")

    async def send_update(self, session_id: str, message: Dict[str, Any]) -> bool:
        """Push an event to the session's socket (no-op when none is connected)."""
        return await self.send(session_id, message)

    async def send_entity_update(self, session_id: str, result: Dict[str, Any]) -> bool:
        """The cumulative entity/PII view after a transcript segment was analysed."""
        return await self.send(
            session_id,
            {"type": "extraction_completed", "session_id": session_id, "result": result, "timestamp": now_iso()},
        )


# Global manager instance
ws_manager = EntityPIIWebSocketManager()


class TextRequest(BaseModel):
    """Request body of the text endpoints (unknown fields ignored; the identity is never read from the body)."""

    model_config = ConfigDict(extra="ignore")

    text: str = Field(default="", max_length=_MAX_TEXT_CHARS)
    redact_pii: bool = True
    replacement_patterns: Optional[Dict[str, str]] = Field(default=None, max_length=32)


def _replacements(message: Dict[str, Any]) -> Optional[Dict[str, str]]:
    raw = message.get("replacement_patterns")
    if not isinstance(raw, dict):
        return None
    return {str(key)[:32]: value for key, value in list(raw.items())[:32] if isinstance(value, str)}


async def _extract_all_events(
    service: OrchestrationService, reply: Responder, owner: str, session_id: str, text: str, redact_pii: bool
) -> None:
    """``extraction_started`` -> ``extraction_completed`` (or ``extraction_error``), merged into the session."""
    await reply({"type": "extraction_started", "session_id": session_id, "timestamp": now_iso()})
    try:
        result = await service.extract_entities_for_session(owner, session_id, text, redact_pii)
    except Exception as exc:  # noqa: BLE001 - reported as a content-free code
        event = error_event(exc, log_event="entity_pii.ws_extract_failed")
        event.update({"type": "extraction_error", "session_id": session_id})
        await reply(event)
        return
    await reply(
        {"type": "extraction_completed", "session_id": session_id, "result": result, "timestamp": now_iso()}
    )


# ------------------------------------------------------------------------------------------------ WebSocket
@router.websocket("/ws/{session_id}")
async def entity_pii_websocket(websocket: WebSocket, session_id: str, owner: str = Depends(require_user)) -> None:
    """Entity extraction and PII tooling for the caller's own session.

    Client sends ``{"action": "extract_all" | "extract_entities" | "detect_pii" | "redact_pii", "text": "...",
    "redact_pii": true}``. Server sends ``extraction_started`` / ``extraction_completed`` (``result``) /
    ``extraction_error``, ``entities_extracted``, ``pii_detected``, ``pii_redacted`` and content-free ``error`` events;
    the live pipeline additionally pushes ``extraction_completed`` as transcript segments are analysed.
    """

    async def handle(service: OrchestrationService, message: Dict[str, Any], reply: Responder) -> None:
        action = message.get("action")
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            await reply(plain_error("text_required", "No text provided"))
            return

        if action == "extract_all":
            redact_pii = message.get("redact_pii", True) is not False
            reply.spawn(_extract_all_events(service, reply, owner, session_id, text, redact_pii))
        elif action == "extract_entities":
            entities = await service.entities_from_text(owner, text)
            await reply(
                {"type": "entities_extracted", "session_id": session_id, "entities": entities, "timestamp": now_iso()}
            )
        elif action == "detect_pii":
            pii = await service.pii_summary_from_text(owner, text)
            await reply({"type": "pii_detected", "session_id": session_id, "pii": pii, "timestamp": now_iso()})
        elif action == "redact_pii":
            result = await service.redact_client_text(owner, text, _replacements(message))
            await reply({"type": "pii_redacted", "session_id": session_id, "result": result, "timestamp": now_iso()})
        else:
            await reply(plain_error("unknown_action", "Unknown action"))

    await serve_socket(websocket, ws_manager, session_id, owner, handle)


# ----------------------------------------------------------------------------------------------------- REST
@router.post("/extract-all/{session_id}")
async def extract_all_endpoint(
    session_id: str,
    request: TextRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Entities (from redacted text) + a PII summary (managed service); the entities are merged into the session."""
    with http_errors("entity_pii.extract_all_failed"):
        return await service.extract_entities_for_session(owner, session_id, request.text, request.redact_pii)


@router.post("/extract-entities")
async def extract_entities_endpoint(
    request: TextRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Entities only (no PII summary); nothing is stored."""
    with http_errors("entity_pii.extract_entities_failed"):
        return {"entities": await service.entities_from_text(owner, request.text)}


@router.post("/detect-pii")
async def detect_pii_endpoint(
    request: TextRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """PII types, counts and a risk level (managed service). Never any raw value."""
    with http_errors("entity_pii.detect_pii_failed"):
        return await service.pii_summary_from_text(owner, request.text)


@router.post("/redact-pii")
async def redact_pii_endpoint(
    request: TextRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """The redacted rendition of the text. The original text is never returned."""
    with http_errors("entity_pii.redact_pii_failed"):
        return await service.redact_client_text(owner, request.text, request.replacement_patterns)


@router.post("/extract-tickers")
async def extract_tickers_endpoint(
    request: TextRequest = Body(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, List[Dict[str, Any]]]:
    """Heuristic ticker symbols found in the (redacted) text."""
    with http_errors("entity_pii.extract_tickers_failed"):
        return {"tickers": await service.tickers_from_text(owner, request.text)}


@router.get("/session/{session_id}")
async def get_session_entities(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The caller's cumulative entity/PII view for the session."""
    with http_errors("entity_pii.read_failed"):
        view = service.entity_aggregate(owner, session_id)
        if view is None:
            raise SessionNotFound("no_entity_data")
        return view


@router.get("/session/{session_id}/entities")
async def get_session_entities_only(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Only the extracted entities of the session."""
    with http_errors("entity_pii.read_failed"):
        view = service.entity_aggregate(owner, session_id)
        if view is None:
            raise SessionNotFound("no_entity_data")
        return {"entities": view["entities"]}


@router.get("/session/{session_id}/pii")
async def get_session_pii(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Only the PII summary (types / counts / risk level) of the session."""
    with http_errors("entity_pii.read_failed"):
        view = service.entity_aggregate(owner, session_id)
        if view is None:
            raise SessionNotFound("no_entity_data")
        return {"pii": view["pii"]}


@router.get("/sessions")
async def list_sessions(
    owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """The caller's sessions that hold entity/PII data."""
    with http_errors("entity_pii.list_failed"):
        sessions = [item["session_id"] for item in service.list_entity_sessions(owner)]
        return {"sessions": sessions, "count": len(sessions)}


@router.delete("/session/{session_id}")
async def delete_session_data(
    session_id: str, owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, str]:
    """Forget the entity/PII data held for the caller's session (the persisted history record is unaffected)."""
    with http_errors("entity_pii.delete_failed"):
        if service.entity_aggregate(owner, session_id) is None:
            raise SessionNotFound("no_entity_data")
        await service.clear_entities(owner, session_id)
        return {"message": f"Data deleted for session {session_id}"}


@router.get("/capabilities")
async def get_capabilities(service: OrchestrationService = Depends(get_service)) -> Dict[str, Any]:
    """Static description of the entity/PII agent (no session data)."""
    with http_errors("entity_pii.capabilities_failed"):
        return service.runtime.entity.get_capabilities()


@router.get("/health")
async def health_check(
    owner: str = Depends(require_user), service: OrchestrationService = Depends(get_service)
) -> Dict[str, Any]:
    """Liveness plus the managed-PII status (mode / readiness only) and the caller's own counters."""
    with http_errors("entity_pii.health_failed"):
        pii = service.runtime.pii.status.to_dict()
        return {
            "status": "healthy" if pii["ready"] else "degraded",
            "agent": "entity_pii",
            "pii_redaction": pii,
            "active_connections": len(ws_manager.active_connections),
            "stored_sessions": len(service.list_entity_sessions(owner)),
            "timestamp": now_iso(),
        }


__all__ = [
    "EntityPIIWebSocketManager",
    "delete_session_data",
    "detect_pii_endpoint",
    "entity_pii_websocket",
    "extract_all_endpoint",
    "extract_entities_endpoint",
    "extract_tickers_endpoint",
    "get_capabilities",
    "get_session_entities",
    "get_session_entities_only",
    "get_session_pii",
    "health_check",
    "list_sessions",
    "redact_pii_endpoint",
    "router",
    "ws_manager",
]
