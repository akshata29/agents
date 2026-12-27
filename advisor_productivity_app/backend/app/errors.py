"""Domain errors and the single exception -> HTTP / WebSocket mapping used by every advisor route.

Every error that leaves the service is **content-free**: a stable ``error`` code, an optional ``reason`` code and a
``quarantined`` flag. Exception text, tracebacks, request bodies, transcript text and upstream error payloads never
reach a response or a log line (``str(exc)`` is deliberately never used) because they can carry client PII.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any, Dict, Iterator, Optional

import structlog
from fastapi import HTTPException

from .agents.speech_transcription_agent import RecordingNoticeRequired, SpeechNotConfigured, SpeechServiceError
from .llm import AdvisorConfigError, AdvisorModelError
from .persistence.advisor_repository import SessionOwnershipError, UnredactedContentError
from .privacy.redacted import PiiRedactionDenied, RawTextRejected
from .runtime import ServiceUnavailable

logger = structlog.get_logger(__name__)


class AdvisorError(Exception):
    """Base class for expected, content-free application errors."""

    code = "internal_error"
    status_code = 500

    def __init__(self, reason: Optional[str] = None) -> None:
        super().__init__(reason or self.code)
        self.reason = reason


class SessionNotFound(AdvisorError):
    code = "session_not_found"
    status_code = 404


class SessionForbidden(AdvisorError):
    """The session id exists but belongs to a different authenticated principal."""

    code = "session_forbidden"
    status_code = 403


class SessionExists(AdvisorError):
    code = "session_exists"
    status_code = 409


class SessionEnded(AdvisorError):
    code = "session_ended"
    status_code = 409


class InvalidRequest(AdvisorError):
    """The request is well-formed JSON but cannot be served; ``reason`` is a short machine code (never user text)."""

    code = "invalid_request"
    status_code = 400


class CapacityExceeded(AdvisorError):
    code = "capacity_exceeded"
    status_code = 429


class PersistenceUnavailable(AdvisorError):
    code = "persistence_unavailable"
    status_code = 503


@dataclass(frozen=True)
class ErrorInfo:
    status_code: int
    code: str
    reason: Optional[str] = None
    quarantined: bool = False

    def body(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {"error": self.code}
        if self.reason:
            body["reason"] = self.reason
        if self.quarantined:
            body["quarantined"] = True
        return body


_MESSAGES: Dict[str, str] = {
    "pii_redaction_unavailable": (
        "The text could not be redacted by the managed PII service, so it was quarantined and not processed."
    ),
    "model_unavailable": "The analysis model is not available.",
    "model_error": "The analysis model returned an error.",
    "speech_unavailable": "Speech transcription is not available.",
    "speech_error": "Speech transcription failed.",
    "recording_notice_required": "The recording notice must be acknowledged before audio is captured.",
    "session_not_found": "Session not found.",
    "session_forbidden": "This session belongs to a different user.",
    "session_exists": "A session with this id already exists.",
    "session_ended": "This session has ended.",
    "invalid_request": "The request cannot be processed.",
    "capacity_exceeded": "Too many active sessions; try again later.",
    "persistence_unavailable": "Session history storage is not configured.",
    "service_not_ready": "The service is starting or shutting down.",
    "internal_error": "An internal error occurred.",
}


def describe(exc: BaseException) -> ErrorInfo:
    """Classify ``exc`` into a content-free :class:`ErrorInfo` (unknown exceptions become ``internal_error``)."""
    if isinstance(exc, AdvisorError):
        return ErrorInfo(exc.status_code, exc.code, exc.reason)
    if isinstance(exc, PiiRedactionDenied):
        return ErrorInfo(503, "pii_redaction_unavailable", exc.reason, quarantined=True)
    if isinstance(exc, ServiceUnavailable):
        return ErrorInfo(503, f"{exc.service}_unavailable", exc.reason)
    if isinstance(exc, SpeechNotConfigured):
        return ErrorInfo(503, "speech_unavailable", getattr(exc, "reason", None))
    if isinstance(exc, SpeechServiceError):
        return ErrorInfo(502, "speech_error", getattr(exc, "reason", None))
    if isinstance(exc, RecordingNoticeRequired):
        return ErrorInfo(403, "recording_notice_required")
    if isinstance(exc, AdvisorModelError):
        return ErrorInfo(502, "model_error")
    if isinstance(exc, AdvisorConfigError):
        return ErrorInfo(503, "model_unavailable", "model_not_configured")
    if isinstance(exc, SessionOwnershipError):
        return ErrorInfo(409, "session_exists", "session_id_in_use")
    if isinstance(exc, (UnredactedContentError, RawTextRejected)):
        # A guard fired: a code path tried to hand unredacted content to a sink. Report it as a server fault.
        return ErrorInfo(500, "internal_error", "privacy_guard")
    return ErrorInfo(500, "internal_error")


def message_for(info: ErrorInfo) -> str:
    return _MESSAGES.get(info.code, _MESSAGES["internal_error"])


def to_http_exception(exc: BaseException, *, log_event: str = "advisor.request_failed") -> HTTPException:
    """Map any exception to an :class:`HTTPException` carrying only a content-free body."""
    if isinstance(exc, HTTPException):
        return exc
    info = describe(exc)
    if info.status_code >= 500:
        # Type name only: never ``str(exc)`` or a traceback (both can echo request/transcript content).
        logger.error(log_event, error_type=type(exc).__name__, error=info.code, reason=info.reason)
    else:
        logger.info(log_event, error_type=type(exc).__name__, error=info.code, reason=info.reason)
    return HTTPException(status_code=info.status_code, detail=info.body())


@contextlib.contextmanager
def http_errors(log_event: str = "advisor.request_failed") -> Iterator[None]:
    """Wrap a route body: any failure leaves as a content-free :class:`HTTPException` (see :func:`describe`)."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped, never echoed
        raise to_http_exception(exc, log_event=log_event) from None


def ws_error_event(exc: BaseException, *, log_event: str = "advisor.ws_failed") -> Dict[str, Any]:
    """The JSON event sent to a WebSocket client for ``exc`` (a superset of the previous ``error`` events)."""
    info = describe(exc)
    if info.status_code >= 500:
        logger.error(log_event, error_type=type(exc).__name__, error=info.code, reason=info.reason)
    else:
        logger.info(log_event, error_type=type(exc).__name__, error=info.code, reason=info.reason)
    event: Dict[str, Any] = {"type": "error", "error": info.code, "message": message_for(info)}
    if info.reason:
        event["reason"] = info.reason
    if info.quarantined:
        event["quarantined"] = True
    return event


class ContentFreeErrorMiddleware:
    """Pure-ASGI safety net for anything that escapes a route (innermost user middleware).

    Starlette's ``ServerErrorMiddleware`` answers an unhandled exception and then **re-raises** it, so the server logs
    the traceback - and an exception message can carry request or transcript content. This middleware answers first
    (a content-free JSON body for HTTP, close code 1011 for WebSockets), logs only the exception *type* and the route
    template (never the concrete path, query string or message) and does not re-raise.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        state = {"started": False, "closed": False}

        async def guarded_send(message: Dict[str, Any]) -> None:
            kind = message.get("type")
            if kind in ("http.response.start", "websocket.accept"):
                state["started"] = True
            elif kind == "websocket.close":
                state["closed"] = True
            await send(message)

        try:
            await self.app(scope, receive, guarded_send)
        except Exception as exc:  # noqa: BLE001 - mapped to a content-free answer, never echoed
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            info = describe(exc)
            logger.error(
                "advisor.unhandled_error",
                error_type=type(exc).__name__,
                error=info.code,
                route=route,
                scope_type=scope_type,
            )
            if scope_type == "http":
                if not state["started"]:
                    body = ('{"error":"%s"}' % info.code).encode("ascii")
                    with contextlib.suppress(Exception):
                        await send(
                            {
                                "type": "http.response.start",
                                "status": info.status_code,
                                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                            }
                        )
                        await send({"type": "http.response.body", "body": body})
            elif not state["closed"]:
                with contextlib.suppress(Exception):
                    await send({"type": "websocket.close", "code": 1011})


__all__ = [
    "AdvisorError",
    "CapacityExceeded",
    "ContentFreeErrorMiddleware",
    "ErrorInfo",
    "InvalidRequest",
    "PersistenceUnavailable",
    "SessionEnded",
    "SessionExists",
    "SessionForbidden",
    "SessionNotFound",
    "describe",
    "http_errors",
    "message_for",
    "to_http_exception",
    "ws_error_event",
]
