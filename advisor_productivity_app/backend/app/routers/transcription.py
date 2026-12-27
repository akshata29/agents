"""Live transcription endpoints (P02-T04): Azure AI Speech -> managed PII redaction -> redacted text only.

Pipeline of one live capture::

    browser PCM audio -> Speech push stream (Entra token credential, audio logging OFF)
        -> SDK callback thread -> bounded in-memory queue (RAW text: never logged, stored, returned or forwarded)
        -> managed Azure AI Language PII redaction -> ``RedactedSegment``
        -> session state + WebSocket ``transcript_chunk`` + sentiment/entity analysis (redacted text only)

* Capture needs (a) an authenticated principal (JWT, validated before the handshake is accepted), (b) an acknowledged
  recording notice and (c) a **ready** managed PII service; otherwise the connection is denied with an explicit,
  content-free reason before any audio is captured.
* A segment that cannot be redacted is **quarantined**: dropped, counted, announced with a ``pii_quarantine`` event and
  never forwarded. Repeated failures halt the capture (fail closed).
* Everything is bound to the authenticated owner. A session id that belongs to someone else is refused (1008 / 403).
* Nothing here logs transcript text; logs carry session ids, counts and reason codes only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, WebSocket

from ..agents.speech_transcription_agent import RawSegment, SpeechServiceError, SpeechStream
from ..auth import WS_POLICY_VIOLATION, require_user
from ..errors import (
    CapacityExceeded,
    InvalidRequest,
    SessionEnded,
    SessionForbidden,
    http_errors,
    ws_error_event,
)
from ..models.ids import validate_session_id
from ..privacy.redacted import REASON_SERVICE_ERROR, PiiRedactionDenied, RedactedSegment
from ..runtime import ServiceUnavailable
from ..services.orchestration_service import OrchestrationService, get_service, peek_service, set_service

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/transcription", tags=["transcription"], dependencies=[Depends(require_user)])

WS_TRY_AGAIN_LATER = 1013
WS_INTERNAL_ERROR = 1011
WS_MESSAGE_TOO_BIG = 1009

MAX_PENDING_SEGMENTS = 500  # raw segments waiting for redaction (older text is never kept beyond this)
MAX_PENDING_ANALYSES = 8  # concurrent per-segment sentiment/entity analyses per capture
MAX_AUDIO_FRAME_BYTES = 1_048_576  # one binary WebSocket frame
UPLOAD_READ_BYTES = 65_536
STOP_TIMEOUT_SECONDS = 15.0
DRAIN_TIMEOUT_SECONDS = 20.0
ANALYSIS_DRAIN_SECONDS = 30.0

_STOP: Any = object()  # queue sentinel (the queue is otherwise raw segments only)


def set_orchestration_service(service: Optional[OrchestrationService]) -> None:
    """Compatibility hook: the service lives in the shared holder used by every router."""
    set_service(service)


# ---------------------------------------------------------------------------------------------------- helpers
def _clean_session_id(session_id: Any) -> str:
    try:
        return validate_session_id(session_id)
    except (ValueError, TypeError):
        raise InvalidRequest("invalid_session_id") from None


def _public_segments(segments: Sequence[RedactedSegment]) -> List[Dict[str, Any]]:
    """Public (redacted) segment dicts; ``*_seconds`` aliases keep the previous REST field names."""
    public: List[Dict[str, Any]] = []
    for segment in segments:
        item = segment.to_public_dict()
        item["start_time_seconds"] = item.get("start_time")
        item["end_time_seconds"] = item.get("end_time")
        public.append(item)
    return public


def _total_duration(public_segments: Sequence[Dict[str, Any]]) -> float:
    ends = [item["end_time"] for item in public_segments if isinstance(item.get("end_time"), (int, float))]
    return float(max(ends)) if ends else 0.0


def _chunk_event(segment: RedactedSegment) -> Dict[str, Any]:
    """The WebSocket ``transcript_chunk`` event (same keys as before, ``text`` is the REDACTED text)."""
    public = segment.to_public_dict()
    return {
        "type": "transcript_chunk",
        "text": public["text"],
        "timestamp": public["timestamp"],
        "speaker": public["speaker"],
        "is_final": True,
        "confidence": public["confidence"],
        "start_time": public["start_time"],
        "end_time": public["end_time"],
        "segment_id": public["segment_id"],
        "redaction": public["redaction"],
    }


# ---------------------------------------------------------------------------------------------------- capture
@dataclass
class _Capture:
    """One live capture. Mutated on the event loop only (SDK threads hand off through ``call_soon_threadsafe``)."""

    session_id: str
    owner: str
    websocket: Optional[WebSocket]
    loop: asyncio.AbstractEventLoop
    stream: Optional[SpeechStream] = None
    queue: "asyncio.Queue[Any]" = field(default_factory=asyncio.Queue)
    consumer: Optional["asyncio.Task[None]"] = None
    analyses: Set["asyncio.Task[None]"] = field(default_factory=set)
    notices: Set["asyncio.Task[None]"] = field(default_factory=set)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    teardown: Optional["asyncio.Future[None]"] = None
    accepting: bool = True  # False once the recogniser has stopped: late callbacks are dropped
    closing: bool = False  # True once teardown no longer accepts new background work
    connected: bool = True
    halted: Optional[str] = None
    audio_bytes: int = 0
    dropped: int = 0
    skipped_analyses: int = 0
    consecutive_failures: int = 0


class TranscriptionWebSocketManager:
    """Owns the live captures. The session registry (ownership, redacted segments) is the orchestration service."""

    def __init__(self) -> None:
        self.active_connections: Dict[str, WebSocket] = {}
        self.session_owners: Dict[str, str] = {}
        self.captures: Dict[str, _Capture] = {}

    # ------------------------------------------------------------------------------------------ ownership
    def claim_session(self, session_id: str, user_id: str) -> bool:
        """Bind a live capture to its owner. ``False`` when another principal already holds the session."""
        return self.session_owners.setdefault(session_id, user_id) == user_id

    def assert_owner(self, session_id: str, user_id: str) -> None:
        bound = self.session_owners.get(session_id)
        if bound is not None and bound != user_id:
            raise HTTPException(status_code=403, detail={"error": "session_forbidden"})

    def release_claim(self, session_id: str, user_id: str) -> None:
        if self.session_owners.get(session_id) == user_id:
            self.session_owners.pop(session_id, None)

    # ------------------------------------------------------------------------------------------ lifecycle
    async def connect(
        self,
        websocket: WebSocket,
        session_id: str,
        owner: str,
        *,
        recording_notice_acknowledged: bool,
    ) -> _Capture:
        """Start Speech capture for an accepted WebSocket (after every gate has passed)."""
        service = peek_service()
        if service is None:
            raise ServiceUnavailable("service", "not_ready")
        runtime = service.runtime
        agent = runtime.speech  # SpeechNotConfigured when the endpoint/credential/SDK is missing
        previous = self.captures.get(session_id)
        if previous is not None and previous.websocket is not websocket:
            # A reconnect replaces the stale capture of the same session (and closes its idle socket).
            await self.disconnect(session_id, capture=previous)
            if previous.websocket is not None:
                with contextlib.suppress(Exception):
                    await previous.websocket.close(code=1000, reason="Superseded by a newer connection")

        capture = _Capture(
            session_id=session_id, owner=owner, websocket=websocket, loop=asyncio.get_running_loop()
        )
        stream = agent.create_continuous_recognizer(recording_notice_acknowledged=recording_notice_acknowledged)
        capture.stream = stream
        on_segment, on_error = self._callbacks(capture)
        agent.attach_handlers(stream, on_segment=on_segment, on_error=on_error)
        capture.consumer = asyncio.create_task(self._consume(capture, service))
        self.captures[session_id] = capture
        self.active_connections[session_id] = websocket
        try:
            await asyncio.to_thread(stream.start)
        except asyncio.CancelledError:
            await self.disconnect(session_id, capture=capture)
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a content-free code
            logger.error("transcription.start_failed", session_id=session_id, error_type=type(exc).__name__)
            await self.disconnect(session_id, capture=capture)
            raise SpeechServiceError("speech_start_failed") from None
        logger.info("transcription.capture_started", session_id=session_id)
        return capture

    async def disconnect(
        self, session_id: str, owner: Optional[str] = None, *, capture: Optional[_Capture] = None
    ) -> None:
        """Stop and clean up a capture (idempotent). ``capture`` pins the exact capture a handler started."""
        current = self.captures.get(session_id)
        target = capture or current
        if target is None:
            if owner is not None:
                self.release_claim(session_id, owner)
            return
        if owner is not None and target.owner != owner:
            return
        if current is target:
            self.captures.pop(session_id, None)
            self.active_connections.pop(session_id, None)
            self.release_claim(session_id, target.owner)
        await self._teardown(target)

    async def shutdown(self) -> None:
        """Stop every live capture (service shutdown); each socket is closed with 1001 (going away)."""
        for session_id in list(self.captures):
            capture = self.captures.get(session_id)
            if capture is None:
                continue
            with contextlib.suppress(Exception):
                await self.disconnect(session_id, capture=capture)
            if capture.websocket is not None:
                with contextlib.suppress(Exception):
                    await capture.websocket.close(code=1001, reason="Service shutting down")

    async def _teardown(self, capture: _Capture) -> None:
        if capture.teardown is None:
            capture.teardown = asyncio.ensure_future(self._do_teardown(capture))
        await asyncio.shield(capture.teardown)

    async def _do_teardown(self, capture: _Capture) -> None:
        stream = capture.stream
        if stream is not None:
            try:
                # Stopping flushes the last recognised utterance; those callbacks are still accepted (accepting=True)
                await asyncio.wait_for(asyncio.to_thread(stream.stop), timeout=STOP_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - includes the timeout
                logger.warning("transcription.stop_failed", session_id=capture.session_id, error_type=type(exc).__name__)
        capture.accepting = False
        consumer = capture.consumer
        if consumer is not None and not consumer.done():
            capture.queue.put_nowait(_STOP)
            try:
                # Everything already recognised is still redacted/recorded; only a stuck consumer is cancelled.
                await asyncio.wait_for(asyncio.shield(consumer), timeout=DRAIN_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - drain timed out: drop what is left
                consumer.cancel()
        running = [task for task in capture.analyses if not task.done()]
        if running:  # let the last segments' analysis land in session state before cleaning up
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*running, return_exceptions=True), timeout=ANALYSIS_DRAIN_SECONDS)
        capture.closing = True
        pending: List["asyncio.Future[Any]"] = [
            task for task in (consumer, *capture.analyses, *capture.notices) if task is not None
        ]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        while not capture.queue.empty():  # raw text never outlives the capture
            capture.queue.get_nowait()
        capture.stream = None
        capture.connected = False
        logger.info("transcription.capture_stopped", session_id=capture.session_id, dropped=capture.dropped)

    # ------------------------------------------------------------------------------------------ SDK hand-off
    def _callbacks(self, capture: _Capture):
        """SDK-thread callbacks: they only hand off to the event loop (never block, never log text)."""
        loop = capture.loop

        def on_segment(raw: RawSegment) -> None:
            with contextlib.suppress(RuntimeError):  # event loop closed while shutting down
                loop.call_soon_threadsafe(self._enqueue, capture, raw)

        def on_error(code: str) -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._schedule_recognition_error, capture, str(code)[:64])

        return on_segment, on_error

    def _enqueue(self, capture: _Capture, raw: RawSegment) -> None:
        if not capture.accepting:
            return
        if capture.queue.qsize() >= MAX_PENDING_SEGMENTS:
            capture.dropped += 1
            self._spawn(capture.notices, capture, self._announce_quarantine(capture, "backlog"))
            return
        capture.queue.put_nowait(raw)

    def _schedule_recognition_error(self, capture: _Capture, code: str) -> None:
        event = {"type": "error", "message": "Recognition error", "error": code}
        self._spawn(capture.notices, capture, self._send(capture, event))

    @staticmethod
    def _spawn(bucket: Set["asyncio.Task[None]"], capture: _Capture, coro: Any) -> Optional["asyncio.Task[None]"]:
        if capture.closing:
            coro.close()
            return None
        task = asyncio.ensure_future(coro)
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    # ------------------------------------------------------------------------------------------ sending
    async def _send(self, capture: _Capture, event: Dict[str, Any]) -> bool:
        websocket = capture.websocket
        if websocket is None or not capture.connected:
            return False
        try:
            async with capture.send_lock:
                await websocket.send_json(event)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the client went away
            capture.connected = False
            logger.info("transcription.ws_send_failed", session_id=capture.session_id, error_type=type(exc).__name__)
            return False

    async def send_event(self, session_id: str, event: Dict[str, Any]) -> bool:
        capture = self.captures.get(session_id)
        return False if capture is None else await self._send(capture, event)

    # ------------------------------------------------------------------------------------------ pipeline
    async def _consume(self, capture: _Capture, service: OrchestrationService) -> None:
        """Single consumer: raw segments are redacted strictly in arrival order, one at a time."""
        while True:
            raw = await capture.queue.get()
            if raw is _STOP:
                return
            try:
                await self._process(capture, service, raw)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a bad segment never stops the capture
                logger.error("transcription.segment_failed", session_id=capture.session_id, error_type=type(exc).__name__)
            finally:
                raw = None  # drop the raw text reference as soon as possible
            if capture.halted:
                return

    async def _process(self, capture: _Capture, service: OrchestrationService, raw: RawSegment) -> None:
        runtime = service.runtime
        try:
            (segment,) = await runtime.pii.redact_segments([raw.for_redaction()])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - PiiRedactionDenied or anything else: quarantine, never pass raw on
            reason = exc.reason if isinstance(exc, PiiRedactionDenied) else REASON_SERVICE_ERROR
            logger.warning(
                "transcription.segment_quarantined",
                session_id=capture.session_id,
                reason=reason,
                error_type=type(exc).__name__,
            )
            await self._quarantine(capture, service, reason)
            return
        capture.consecutive_failures = 0
        try:
            await service.ingest_segment(capture.owner, capture.session_id, segment)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - capacity / ended session: tell the client, keep nothing
            if isinstance(exc, (CapacityExceeded, SessionEnded)):
                await self._halt(capture, exc.code, exc.reason)
            else:
                await self._send(capture, ws_error_event(exc, log_event="transcription.ingest_failed"))
            return
        await self._send(capture, _chunk_event(segment))
        self._schedule_analysis(capture, service, segment)

    async def _quarantine(self, capture: _Capture, service: OrchestrationService, reason: str) -> None:
        count = await service.record_quarantine(capture.owner, capture.session_id)
        capture.consecutive_failures += 1
        await self._send(
            capture, {"type": "pii_quarantine", "reason": reason, "quarantined_segments": count, "quarantined": True}
        )
        limit = int(service.runtime.settings.pii_max_consecutive_failures)
        if capture.consecutive_failures >= limit:
            await self._halt(capture, "pii_redaction_unavailable", reason, quarantined=True)

    async def _announce_quarantine(self, capture: _Capture, reason: str) -> None:
        service = peek_service()
        count = 0
        if service is not None:
            count = await service.record_quarantine(capture.owner, capture.session_id)
        await self._send(
            capture, {"type": "pii_quarantine", "reason": reason, "quarantined_segments": count, "quarantined": True}
        )

    async def _halt(self, capture: _Capture, code: str, reason: Optional[str], *, quarantined: bool = False) -> None:
        """Stop capturing (fail closed): announce, stop the recogniser and close the socket."""
        if capture.halted:
            return
        capture.halted = code
        capture.accepting = False
        event: Dict[str, Any] = {"type": "error", "error": code, "message": "Transcription was stopped."}
        if reason:
            event["reason"] = reason
        if quarantined:
            event["quarantined"] = True
        await self._send(capture, event)
        stream = capture.stream
        if stream is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(stream.stop), timeout=STOP_TIMEOUT_SECONDS)
        websocket = capture.websocket
        if websocket is not None and capture.connected:
            with contextlib.suppress(Exception):
                await websocket.close(code=WS_TRY_AGAIN_LATER, reason="Transcription stopped")
        logger.warning("transcription.capture_halted", session_id=capture.session_id, error=code, reason=reason)

    def _schedule_analysis(self, capture: _Capture, service: OrchestrationService, segment: RedactedSegment) -> None:
        if len(capture.analyses) >= MAX_PENDING_ANALYSES:
            capture.skipped_analyses += 1
            logger.debug("transcription.analysis_skipped", session_id=capture.session_id, reason="backlog")
            return
        self._spawn(capture.analyses, capture, self._analyse(capture, service, segment))

    async def _analyse(self, capture: _Capture, service: OrchestrationService, segment: RedactedSegment) -> None:
        try:
            outcome = await service.analyze_segment(capture.owner, capture.session_id, segment)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("transcription.analysis_failed", session_id=capture.session_id, error_type=type(exc).__name__)
            return
        # Lazy imports: the broadcast managers live in the routers that own those sockets.
        if outcome.get("sentiment") is not None:
            from .sentiment import sentiment_ws_manager  # noqa: PLC0415

            await sentiment_ws_manager.send_sentiment_update(capture.session_id, outcome["sentiment"])
        if outcome.get("entity_update") is not None:
            from ..api.entity_pii import ws_manager as entity_ws_manager  # noqa: PLC0415

            await entity_ws_manager.send_entity_update(capture.session_id, outcome["entity_update"])

    # ------------------------------------------------------------------------------------------ audio / reads
    def push_audio_data(self, session_id: str, audio_data: bytes, owner: Optional[str] = None) -> bool:
        """Push raw PCM into the live recogniser. ``False`` when there is no active capture for the caller."""
        capture = self.captures.get(session_id)
        if capture is None or not capture.accepting or capture.stream is None:
            return False
        if owner is not None and capture.owner != owner:
            return False
        limit = self._audio_limit()
        if capture.audio_bytes + len(audio_data) > limit:
            raise CapacityExceeded("audio_limit")
        capture.stream.write(audio_data)
        capture.audio_bytes += len(audio_data)
        return True

    @staticmethod
    def _audio_limit() -> int:
        service = peek_service()
        configured = getattr(getattr(getattr(service, "runtime", None), "settings", None), "max_upload_size", None)
        return int(configured) if configured else 524_288_000

    def get_session_transcript(self, owner: str, session_id: str) -> List[Dict[str, Any]]:
        service = peek_service()
        if service is None:
            return []
        return _public_segments(service.segments(owner, session_id))


ws_manager = TranscriptionWebSocketManager()


# ---------------------------------------------------------------------------------------------------- WebSocket
async def _reject(websocket: WebSocket, code: int, reason: str) -> None:
    with contextlib.suppress(Exception):
        await websocket.close(code=code, reason=reason)


async def _deny_after_accept(websocket: WebSocket, exc: BaseException, close_code: int) -> None:
    """Explicit, content-free denial after the handshake (so the client can show *why*), then close."""
    with contextlib.suppress(Exception):
        await websocket.send_json(ws_error_event(exc, log_event="transcription.capture_denied"))
    await _reject(websocket, close_code, "Transcription unavailable")


@router.websocket("/ws/{session_id}")
async def transcription_websocket(
    websocket: WebSocket,
    session_id: str,
    recording_notice_acknowledged: bool = Query(False),
    owner: str = Depends(require_user),
) -> None:
    """Live transcription. Binary frames = 16 kHz/16-bit mono PCM; text frames = JSON control messages."""
    if recording_notice_acknowledged is not True:
        await _reject(websocket, WS_POLICY_VIOLATION, "Recording notice must be acknowledged")
        return
    service = peek_service()
    if service is None:
        await _reject(websocket, WS_TRY_AGAIN_LATER, "Service not ready")
        return
    if not ws_manager.claim_session(session_id, owner):
        await _reject(websocket, WS_POLICY_VIOLATION, "Session belongs to another user")
        return

    capture: Optional[_Capture] = None
    try:
        try:
            state = service.ensure_session(owner, session_id)
            if state.status == "ended":
                raise SessionEnded()
        except (SessionForbidden, InvalidRequest, SessionEnded):
            await _reject(websocket, WS_POLICY_VIOLATION, "Session unavailable")
            return
        except CapacityExceeded:
            await _reject(websocket, WS_TRY_AGAIN_LATER, "Too many active sessions")
            return

        await websocket.accept()
        status = service.runtime.pii.status
        if not status.ready:
            # Explicit denial *before* any audio is captured: no managed PII redaction means no capture.
            await _deny_after_accept(websocket, PiiRedactionDenied(status.reason or "service_not_configured"), WS_TRY_AGAIN_LATER)
            return
        try:
            capture = await ws_manager.connect(
                websocket, session_id, owner, recording_notice_acknowledged=recording_notice_acknowledged
            )
        except Exception as exc:  # noqa: BLE001 - SpeechNotConfigured / SpeechServiceError / RecordingNoticeRequired ...
            await _deny_after_accept(websocket, exc, WS_INTERNAL_ERROR)
            return
        await ws_manager.send_event(
            session_id, {"type": "capture_started", "session_id": session_id, "pii_redaction": status.to_dict()}
        )

        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            data = message.get("bytes")
            if data is not None:
                if len(data) > MAX_AUDIO_FRAME_BYTES:
                    await _reject(websocket, WS_MESSAGE_TOO_BIG, "Audio frame too large")
                    break
                try:
                    ws_manager.push_audio_data(session_id, data, owner)
                except CapacityExceeded as exc:
                    await ws_manager.send_event(session_id, ws_error_event(exc))
                    break
                continue
            text = message.get("text")
            if text is None:
                continue
            try:
                control = json.loads(text)
            except ValueError:
                logger.warning("transcription.invalid_control_message", session_id=session_id, char_len=len(text))
                await ws_manager.send_event(
                    session_id, {"type": "error", "error": "invalid_message", "message": "Control messages must be JSON."}
                )
                continue
            kind = control.get("type") if isinstance(control, dict) else None
            if kind == "stop":
                break
            if kind == "get_transcript":
                segments = ws_manager.get_session_transcript(owner, session_id)
                await ws_manager.send_event(
                    session_id, {"type": "transcript", "segments": segments, "count": len(segments)}
                )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - disconnects and unexpected failures: log the type only
        logger.info("transcription.ws_closed", session_id=session_id, error_type=type(exc).__name__)
    finally:
        if capture is not None:
            await ws_manager.disconnect(session_id, capture=capture)
        else:
            ws_manager.release_claim(session_id, owner)  # claim taken above, no capture started


# ---------------------------------------------------------------------------------------------------- REST
@router.post("/upload")
async def upload_audio_chunk(
    audio: UploadFile = File(...),
    session_id: str = Form(...),
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Push PCM audio (16 kHz/16-bit/mono) into the live recogniser of the caller's own session."""
    with http_errors("transcription.upload_failed"):
        session_id = _clean_session_id(session_id)
        ws_manager.assert_owner(session_id, owner)
        service.find_state(owner, session_id)  # a session owned by someone else raises 403
        capture = ws_manager.captures.get(session_id)
        if capture is None or capture.owner != owner or not capture.accepting:
            return {
                "status": "no_active_session",
                "message": "No active transcription session for this session_id",
                "session_id": session_id,
            }
        try:
            while True:
                chunk = await audio.read(UPLOAD_READ_BYTES)
                if not chunk:
                    break
                if not ws_manager.push_audio_data(session_id, chunk, owner):
                    return {
                        "status": "no_active_session",
                        "message": "No active transcription session for this session_id",
                        "session_id": session_id,
                    }
        except CapacityExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - never echo the exception text
            logger.warning("transcription.upload_push_failed", session_id=session_id, error_type=type(exc).__name__)
            return {
                "status": "error",
                "message": "Failed to push audio to the recognition stream",
                "session_id": session_id,
            }
        return {"status": "success", "message": "Audio pushed to recognition stream", "session_id": session_id}


@router.get("/session/{session_id}/transcript")
async def get_session_transcript(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """The REDACTED transcript segments of the caller's own session."""
    with http_errors("transcription.transcript_failed"):
        ws_manager.assert_owner(session_id, owner)
        segments = _public_segments(service.segments(owner, session_id))
        return {
            "session_id": session_id,
            "segments": segments,
            "count": len(segments),
            "total_duration_seconds": _total_duration(segments),
        }


@router.post("/session/{session_id}/stop")
async def stop_session_transcription(
    session_id: str,
    owner: str = Depends(require_user),
    service: OrchestrationService = Depends(get_service),
) -> Dict[str, Any]:
    """Stop live capture for the caller's own session (idempotent)."""
    with http_errors("transcription.stop_failed"):
        ws_manager.assert_owner(session_id, owner)
        service.get_state(owner, session_id)  # 404 unknown / 403 foreign
        await ws_manager.disconnect(session_id, owner)
        return {"status": "success", "message": f"Transcription stopped for session {session_id}"}


__all__ = [
    "TranscriptionWebSocketManager",
    "router",
    "set_orchestration_service",
    "ws_manager",
]
