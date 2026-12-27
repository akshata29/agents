"""Shared plumbing for the advisor analysis WebSockets (sentiment, recommendations, summary, entity/PII).

* **Authorize before accept.** The caller's JWT principal is validated by the ``require_user`` dependency *before* the
  handshake completes (HTTP 401 / WS 1008). ``authorize`` then checks that the principal may use the session id
  (a session owned by someone else is refused with 1008) *before* ``accept()``.
* **Owner-bound registry.** One socket per session per endpoint; a reconnect supersedes the stale socket, and a stale
  handler can never tear down its replacement.
* **Bounded, content-free I/O.** Messages are size-capped and must be JSON objects; failures are reported with the stable
  codes of :mod:`app.errors` (never exception text) and logs carry session ids, counts and type names only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

import structlog
from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from .auth import WS_POLICY_VIOLATION
from .errors import CapacityExceeded, InvalidRequest, SessionForbidden, ws_error_event
from .services.orchestration_service import OrchestrationService, peek_service

logger = structlog.get_logger(__name__)

WS_TRY_AGAIN_LATER = 1013
WS_MESSAGE_TOO_BIG = 1009

Reply = Callable[[Dict[str, Any]], Awaitable[bool]]
MessageHandler = Callable[[OrchestrationService, Dict[str, Any], "Responder"], Awaitable[None]]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def error_event(exc: BaseException, *, log_event: str = "advisor.ws_failed") -> Dict[str, Any]:
    """A content-free ``error`` event (see :func:`app.errors.ws_error_event`) with a timestamp."""
    event = ws_error_event(exc, log_event=log_event)
    event["timestamp"] = now_iso()
    return event


def plain_error(code: str, message: str) -> Dict[str, Any]:
    """An ``error`` event for a client mistake that has no exception (empty text, unknown message type ...)."""
    return {"type": "error", "timestamp": now_iso(), "error": code, "message": message}


async def close_quietly(websocket: WebSocket, code: int, reason: str = "") -> None:
    with contextlib.suppress(Exception):
        await websocket.close(code=code, reason=reason)


async def authorize(websocket: WebSocket, session_id: str, owner: str) -> Optional[OrchestrationService]:
    """Pre-accept gate: the service is ready and ``owner`` may use ``session_id``. Closes the socket on refusal."""
    service = peek_service()
    if service is None:
        await close_quietly(websocket, WS_TRY_AGAIN_LATER, "Service not ready")
        return None
    try:
        service.ensure_session(owner, session_id)
    except (SessionForbidden, InvalidRequest):
        await close_quietly(websocket, WS_POLICY_VIOLATION, "Session unavailable")
        return None
    except CapacityExceeded:
        await close_quietly(websocket, WS_TRY_AGAIN_LATER, "Too many active sessions")
        return None
    return service


@dataclass
class _Connection:
    websocket: WebSocket
    owner: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


MAX_BACKGROUND_TASKS = 8


class Responder:
    """Per-connection helper handed to message handlers.

    ``await responder(payload)`` sends a JSON event to *this* connection (``False`` when it is gone). ``spawn(coro)``
    runs long work (model calls) in a tracked background task so the socket keeps answering ping/pong; every pending
    task is cancelled when the connection ends, and a connection may not have more than ``MAX_BACKGROUND_TASKS`` at once.
    """

    def __init__(self, registry: "SessionSocketRegistry", session_id: str, websocket: WebSocket) -> None:
        self._registry = registry
        self._session_id = session_id
        self._websocket = websocket
        self._tasks: set = set()

    async def __call__(self, payload: Dict[str, Any]) -> bool:
        return await self._registry.send(self._session_id, payload, websocket=self._websocket)

    def spawn(self, coro: Awaitable[Any]) -> "asyncio.Task[Any]":
        if len(self._tasks) >= MAX_BACKGROUND_TASKS:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            raise CapacityExceeded("too_many_requests")
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def cancel_all(self) -> None:
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()


class SessionSocketRegistry:
    """Live sockets of one endpoint, keyed by session id (one socket per session)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._connections: Dict[str, _Connection] = {}

    @property
    def active_connections(self) -> Dict[str, WebSocket]:
        """Snapshot ``{session_id: websocket}`` (read-only view)."""
        return {session_id: conn.websocket for session_id, conn in self._connections.items()}

    def owner_of(self, session_id: str) -> Optional[str]:
        conn = self._connections.get(session_id)
        return None if conn is None else conn.owner

    async def connect(self, websocket: WebSocket, session_id: str, owner: str) -> None:
        """Accept the handshake and register the socket; a previous socket of the session is superseded."""
        await websocket.accept()
        previous = self._connections.get(session_id)
        self._connections[session_id] = _Connection(websocket, owner)
        if previous is not None and previous.websocket is not websocket:
            await close_quietly(previous.websocket, 1000, "Superseded by a newer connection")
        logger.info(f"{self.name}.ws_connected", session_id=session_id, total_connections=len(self._connections))

    def disconnect(self, session_id: str, websocket: Optional[WebSocket] = None) -> None:
        """Forget the socket. With ``websocket`` given, only if it is still the registered one (stale handler guard)."""
        conn = self._connections.get(session_id)
        if conn is None or (websocket is not None and conn.websocket is not websocket):
            return
        del self._connections[session_id]
        logger.info(f"{self.name}.ws_disconnected", session_id=session_id, remaining_connections=len(self._connections))

    async def send(self, session_id: str, payload: Dict[str, Any], *, websocket: Optional[WebSocket] = None) -> bool:
        """Send ``payload`` to the session's socket. ``False`` when there is none (or sending failed)."""
        conn = self._connections.get(session_id)
        if conn is None or (websocket is not None and conn.websocket is not websocket):
            return False
        try:
            async with conn.lock:
                await conn.websocket.send_json(payload)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the client went away; never log the payload
            logger.info(f"{self.name}.ws_send_failed", session_id=session_id, error_type=type(exc).__name__)
            self.disconnect(session_id, conn.websocket)
            return False


async def _read_json(websocket: WebSocket, max_chars: int) -> Optional[Dict[str, Any]]:
    """Next JSON-object message. ``None`` (after the caller is told) for oversize/binary/non-JSON frames."""
    message = await websocket.receive()
    if message.get("type") == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    text = message.get("text")
    if text is None:
        return {"type": "__invalid__", "reason": "binary"}
    if len(text) > max_chars:
        return {"type": "__invalid__", "reason": "too_large"}
    try:
        data = json.loads(text)
    except ValueError:
        return {"type": "__invalid__", "reason": "invalid_json"}
    if not isinstance(data, dict):
        return {"type": "__invalid__", "reason": "not_an_object"}
    return data


async def serve_socket(
    websocket: WebSocket,
    registry: SessionSocketRegistry,
    session_id: str,
    owner: str,
    handler: MessageHandler,
    *,
    error_type: str = "error",
) -> None:
    """Authorize, accept and run the message loop of one analysis socket.

    ``handler(service, message, reply)`` is called per JSON message. Failures inside it are reported to the client as
    content-free ``error`` events (``error_type`` names the event) and the loop continues; only a disconnect ends it.
    """
    service = await authorize(websocket, session_id, owner)
    if service is None:
        return
    await registry.connect(websocket, session_id, owner)
    reply = Responder(registry, session_id, websocket)

    max_chars = int(service.runtime.settings.max_request_text_chars) * 2 + 8192
    try:
        while True:
            message = await _read_json(websocket, max_chars)
            if message is None or message.get("type") == "__invalid__":
                reason = (message or {}).get("reason", "invalid_json")
                logger.info(f"{registry.name}.ws_invalid_message", session_id=session_id, reason=reason)
                event = plain_error("invalid_message", "Messages must be JSON objects of reasonable size.")
                event["type"] = error_type
                await reply(event)
                continue
            try:
                await handler(service, message, reply)
            except (asyncio.CancelledError, WebSocketDisconnect):
                raise
            except Exception as exc:  # noqa: BLE001 - one failed message never closes the socket
                event = error_event(exc, log_event=f"{registry.name}.ws_message_failed")
                event["type"] = error_type
                await reply(event)
    except WebSocketDisconnect:
        logger.info(f"{registry.name}.ws_client_disconnected", session_id=session_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - protocol error: log the type only
        logger.info(f"{registry.name}.ws_closed", session_id=session_id, error_type=type(exc).__name__)
    finally:
        registry.disconnect(session_id, websocket)
        await reply.cancel_all()


__all__ = [
    "MAX_BACKGROUND_TASKS",
    "MessageHandler",
    "Reply",
    "Responder",
    "SessionSocketRegistry",
    "WS_MESSAGE_TOO_BIG",
    "WS_TRY_AGAIN_LATER",
    "authorize",
    "close_quietly",
    "error_event",
    "now_iso",
    "plain_error",
    "serve_socket",
]
