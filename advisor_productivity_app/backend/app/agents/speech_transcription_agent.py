"""Speech transcription agent (GA, P02-T04): keyless Azure AI Speech with Microsoft Entra token authentication.

Authentication
    ``SpeechConfig(endpoint=<custom-subdomain URL>, token_credential=<synchronous Entra TokenCredential>)``. The Speech SDK
    calls the credential itself (``get_token("https://cognitiveservices.azure.com/.default")``) whenever it needs a token,
    including the periodic renewal of a long-running session, so nothing here handles, caches or logs a bearer token. There
    is **no** subscription key, key credential, connection string or region+key fallback: a missing endpoint/credential is
    an explicit :class:`SpeechNotConfigured` denial.

Privacy (COND-PRIV-01 / COND-PRIV-02)
    * Service-side audio/transcript logging is explicitly OFF.
    * The only thing this module ever holds in clear text is a :class:`RawSegment` (``repr`` hides the text). It exists in
      process memory until the caller hands it to the managed PII service; it is never logged, persisted, returned or
      forwarded, and nothing is written to local disk.
    * ``transcribe_file`` returns **redacted** segments only; a segment the PII service refuses is quarantined (dropped and
      counted), never forwarded.
    * Live capture requires ``recording_notice_acknowledged is True`` (checked before any audio resource is created).

The Speech SDK is imported lazily so the rest of the application (text analysis) still starts on a platform where the
native Speech libraries are missing; Speech is then reported as unavailable rather than crashing the process.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import structlog
from accelerator_common.identity.credentials import KeylessCredentialRequired, require_keyless_credential

from ..privacy.redacted import PiiRedactionDenied, RedactedSegment, safe_speaker_label
from .common import utc_now_iso

logger = structlog.get_logger(__name__)

#: Ticks per second used by the Speech SDK for ``offset``/``duration`` (100 ns units).
_TICKS_PER_SECOND = 10_000_000

#: Financial terminology hints (improves recognition of domain vocabulary; static, contains no client data).
FINANCIAL_PHRASES = (
    "401k", "IRA", "Roth IRA", "mutual fund", "ETF", "index fund",
    "stock portfolio", "bond allocation", "asset allocation",
    "risk tolerance", "market volatility", "diversification",
    "retirement planning", "estate planning", "tax planning",
    "capital gains", "dividend yield", "expense ratio",
    "rebalancing", "dollar cost averaging", "fiduciary",
    "annuity", "beneficiary", "securities", "SEC", "FINRA",
)

_ADVISOR_INDICATORS = (
    "let me explain", "i recommend", "based on your", "we can",
    "our recommendation", "the market", "your portfolio",
    "risk tolerance", "investment objective", "financial goals",
)
_CLIENT_INDICATORS = (
    "i want", "i'm concerned", "my retirement", "my savings",
    "i think", "i feel", "can you", "what about",
    "i don't understand", "my account", "my 401k",
)


class RecordingNoticeRequired(PermissionError):
    """Raised when live audio capture is attempted without an acknowledged recording notice."""


class SpeechNotConfigured(RuntimeError):
    """Azure AI Speech cannot be used (endpoint/credential/SDK missing). ``reason`` is a content-free code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SpeechServiceError(RuntimeError):
    """The Speech service reported an error. ``reason`` is a content-free code (never the service's message)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def load_speech_sdk() -> Any:
    """Import the Speech SDK on demand (see the module docstring)."""
    try:
        import azure.cognitiveservices.speech as sdk  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - missing wheel / missing native library
        raise SpeechNotConfigured("speech_sdk_unavailable") from None
    return sdk


@dataclass(frozen=True)
class RawSegment:
    """RAW recognition output - in-memory only. Never log, persist, return or forward it; redact it first."""

    text: str = field(repr=False)
    confidence: Optional[float] = None
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    speaker: str = "unknown"
    timestamp: Optional[str] = None
    segment_id: Optional[str] = None

    def __str__(self) -> str:  # pragma: no cover - defensive: never render the text
        return f"RawSegment(chars={len(self.text)})"

    def for_redaction(self) -> Dict[str, Any]:
        """The only sanctioned consumer is ``PiiRedactionService.redact_segments``."""
        return {
            "text": self.text,
            "speaker": self.speaker,
            "timestamp": self.timestamp,
            "confidence": self.confidence,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "segment_id": self.segment_id,
        }


def _cancellation_code(error_code: Any) -> str:
    name = getattr(error_code, "name", None) or str(error_code or "")
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in str(name)).strip("_").lower()
    return f"speech_{cleaned}" if cleaned and cleaned != "noerror" else "speech_error"


class SpeechStream:
    """A live recognizer plus its push stream. Audio goes in through :meth:`write`; text leaves only via callbacks."""

    def __init__(self, recognizer: Any, push_stream: Any) -> None:
        self.recognizer = recognizer
        self._push_stream = push_stream
        self._closed = False

    def write(self, pcm: bytes) -> None:
        """Push raw PCM (16 kHz, 16-bit, mono) to the recogniser."""
        if not self._closed:
            self._push_stream.write(pcm)

    def start(self) -> None:
        """Start continuous recognition (blocking: call through ``asyncio.to_thread``)."""
        self.recognizer.start_continuous_recognition_async().get()

    def stop(self) -> None:
        """Stop recognition and close the audio stream (best effort, idempotent; blocking)."""
        if self._closed:
            return
        self._closed = True
        try:
            self.recognizer.stop_continuous_recognition_async().get()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            logger.warning("speech.stop_failed", error_type=type(exc).__name__)
        try:
            self._push_stream.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("speech.stream_close_failed", error_type=type(exc).__name__)


class SpeechTranscriptionAgent:
    """Keyless real-time/file speech-to-text tuned for financial advisory conversations."""

    def __init__(
        self,
        settings: Any,
        credential: Any = None,
        *,
        name: str = "speech_transcription",
        description: str = "Real-time speech transcription optimized for financial conversations",
    ) -> None:
        self.name = name
        self.description = description
        self.app_settings = settings
        self._financial_phrases = list(FINANCIAL_PHRASES)
        self.speech_config = self._build_speech_config(settings, credential)
        if getattr(settings, "enable_speaker_diarization", False):
            logger.warning("speech.diarization_not_implemented", detail="speaker labels are a keyword heuristic")
        logger.info(
            "speech.initialized",
            language=getattr(settings, "azure_speech_language", None),
            auth="entra_token_credential",
        )

    # ------------------------------------------------------------------------------------------ configuration
    @staticmethod
    def _build_speech_config(settings: Any, credential: Any) -> Any:
        endpoint = getattr(settings, "speech_endpoint", None)
        if not endpoint:
            raise SpeechNotConfigured("speech_endpoint_not_configured")
        if credential is None:
            raise SpeechNotConfigured("auth_unavailable")
        try:
            require_keyless_credential(credential, component="advisor-speech")
        except KeylessCredentialRequired:
            raise SpeechNotConfigured("keyless_credential_required") from None
        if inspect.iscoroutinefunction(getattr(credential, "get_token", None)):
            # The SDK invokes get_token on its own thread and needs a synchronous credential.
            raise SpeechNotConfigured("sync_token_credential_required")

        sdk = load_speech_sdk()
        config = sdk.SpeechConfig(endpoint=str(endpoint), token_credential=credential)
        config.speech_recognition_language = getattr(settings, "azure_speech_language", "en-US")
        config.request_word_level_timestamps()
        config.output_format = sdk.OutputFormat.Detailed  # includes confidence scores
        config.set_profanity(sdk.ProfanityOption.Masked)
        # COND-PRIV-01: never opt in to service-side audio/transcript logging (30-day retention).
        config.set_property(sdk.PropertyId.SpeechServiceConnection_EnableAudioLogging, "false")
        return config

    def _apply_phrase_list(self, recognizer: Any) -> None:
        """Bias recognition toward financial vocabulary (static phrases only)."""
        try:
            sdk = load_speech_sdk()
            grammar = sdk.PhraseListGrammar.from_recognizer(recognizer)
            for phrase in self._financial_phrases:
                grammar.addPhrase(phrase)
        except Exception as exc:  # noqa: BLE001 - recognition still works without hints
            logger.warning("speech.phrase_list_failed", error_type=type(exc).__name__)

    # ------------------------------------------------------------------------------------------ introspection
    @property
    def capabilities(self) -> List[str]:
        return [
            "real_time_transcription",
            "file_transcription",
            "financial_terminology",
            "word_timestamps",
            "continuous_recognition",
            "speaker_label_heuristic",
        ]

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "language": getattr(self.speech_config, "speech_recognition_language", None),
            "capabilities": self.capabilities,
            "auth": "microsoft_entra_token_credential",
            "audio_logging": "off",
            "speaker_labels": "keyword heuristic (advisor/client/unknown); not diarization",
            "output": "redacted segments only (managed Azure AI Language PII)",
        }

    # ------------------------------------------------------------------------------------------ gates
    @staticmethod
    def require_recording_notice(recording_notice_acknowledged: bool) -> None:
        """Fail closed unless the recording notice was acknowledged (must be exactly ``True``)."""
        if recording_notice_acknowledged is not True:
            raise RecordingNoticeRequired("Recording notice must be acknowledged before live audio capture starts")

    # ------------------------------------------------------------------------------------------ live capture
    def create_continuous_recognizer(self, *, recording_notice_acknowledged: bool = False) -> SpeechStream:
        """Create a recogniser fed by a 16 kHz/16-bit/mono push stream (after the recording-notice gate)."""
        self.require_recording_notice(recording_notice_acknowledged)
        sdk = load_speech_sdk()
        audio_format = sdk.audio.AudioStreamFormat(samples_per_second=16000, bits_per_sample=16, channels=1)
        push_stream = sdk.audio.PushAudioInputStream(stream_format=audio_format)
        recognizer = sdk.SpeechRecognizer(
            speech_config=self.speech_config,
            audio_config=sdk.audio.AudioConfig(stream=push_stream),
        )
        self._apply_phrase_list(recognizer)
        return SpeechStream(recognizer, push_stream)

    def attach_handlers(
        self,
        stream: SpeechStream,
        *,
        on_segment: Callable[[RawSegment], None],
        on_error: Callable[[str], None],
        on_stopped: Optional[Callable[[], None]] = None,
    ) -> None:
        """Wire SDK events to plain callbacks (they run on SDK threads and must hand off quickly)."""
        sdk = load_speech_sdk()
        recognizer = stream.recognizer

        def _recognized(evt: Any) -> None:
            reason = evt.result.reason
            if reason == sdk.ResultReason.RecognizedSpeech:
                segment = self.raw_segment_from_result(evt.result)
                if segment is not None:
                    logger.debug("speech.recognized", char_len=len(segment.text))
                    on_segment(segment)
            elif reason == sdk.ResultReason.NoMatch:
                logger.debug("speech.nomatch")

        def _canceled(evt: Any) -> None:
            details = getattr(evt, "cancellation_details", None)
            reason = getattr(details, "reason", None) or getattr(evt, "reason", None)
            if reason == sdk.CancellationReason.Error:
                code = _cancellation_code(getattr(details, "error_code", None) or getattr(evt, "error_code", None))
                logger.error("speech.canceled", reason_code=code)  # never the service's error text
                on_error(code)

        def _stopped(_evt: Any) -> None:
            logger.info("speech.session_stopped")
            if on_stopped is not None:
                on_stopped()

        recognizer.recognized.connect(_recognized)
        recognizer.canceled.connect(_canceled)
        recognizer.session_stopped.connect(_stopped)
        recognizer.session_started.connect(lambda _evt: logger.info("speech.session_started"))

    # ------------------------------------------------------------------------------------------ file transcription
    async def transcribe_file(
        self,
        audio_file_path: str,
        session_id: str,
        pii: Any,
        *,
        timeout_seconds: float = 600.0,
    ) -> Dict[str, Any]:
        """Transcribe a local audio file and return **redacted** segments only.

        Raw text is collected in memory, redacted by ``pii`` (managed Azure AI Language PII) and discarded. A segment the
        service refuses is quarantined (dropped + counted); if every segment is refused :class:`PiiRedactionDenied` is
        raised. The file path is never echoed back.
        """
        if not isinstance(audio_file_path, str) or not os.path.isfile(audio_file_path):
            raise SpeechServiceError("audio_file_not_found")
        sdk = load_speech_sdk()

        raw_segments: List[RawSegment] = []
        errors: List[str] = []
        finished = threading.Event()

        recognizer = sdk.SpeechRecognizer(
            speech_config=self.speech_config,
            audio_config=sdk.audio.AudioConfig(filename=audio_file_path),
        )
        self._apply_phrase_list(recognizer)
        stream = SpeechStream(recognizer, _NullPushStream())

        def _on_segment(segment: RawSegment) -> None:
            raw_segments.append(segment)

        def _on_error(code: str) -> None:
            errors.append(code)
            finished.set()

        self.attach_handlers(stream, on_segment=_on_segment, on_error=_on_error, on_stopped=finished.set)
        # CancellationReason.EndOfStream (normal end of a file) also ends the session -> session_stopped fires.
        try:
            await asyncio.to_thread(stream.start)
            completed = await asyncio.to_thread(finished.wait, timeout_seconds)
        finally:
            await asyncio.to_thread(stream.stop)
        if errors:
            raise SpeechServiceError(errors[0])
        if not completed:
            raise SpeechServiceError("speech_timeout")

        total_segments = len(raw_segments)
        redacted: List[RedactedSegment] = []
        quarantined = 0
        last_reason: Optional[str] = None
        for index, raw in enumerate(raw_segments):
            payload = raw.for_redaction()
            payload["segment_id"] = f"seg-{index}"
            try:
                redacted.extend(await pii.redact_segments([payload]))
            except PiiRedactionDenied as exc:
                quarantined += 1
                last_reason = exc.reason
        raw_segments.clear()  # raw text is not retained
        if total_segments and not redacted:
            raise PiiRedactionDenied(last_reason or "service_error")
        if not total_segments:
            logger.info("speech.file_no_speech", session_id=session_id)

        segments = [self._legacy_segment(segment) for segment in redacted]
        entity_totals: Dict[str, int] = {}
        for segment in redacted:
            for key, value in segment.text.counts.items():
                entity_totals[key] = entity_totals.get(key, 0) + value
        logger.info(
            "speech.file_transcribed",
            session_id=session_id,
            segments=len(redacted),
            quarantined=quarantined,
        )
        return {
            "session_id": session_id,
            "transcription_segments": segments,
            "full_transcription": " ".join(segment.text.text for segment in redacted if segment.text.text),
            "segment_count": len(redacted),
            "quarantined_segments": quarantined,
            "transcript_complete": quarantined == 0,
            "total_duration_seconds": sum(item["duration_seconds"] for item in segments),
            "language": getattr(self.speech_config, "speech_recognition_language", None),
            "redaction": {
                "source": redacted[0].text.source if redacted else None,
                "entities": entity_totals,
            },
            "processing_timestamp": utc_now_iso(),
        }

    @staticmethod
    def _legacy_segment(segment: RedactedSegment) -> Dict[str, Any]:
        """Redacted segment in the former ``transcription_segments`` shape (plus redaction metadata)."""
        start = segment.start_time or 0.0
        end = segment.end_time if segment.end_time is not None else start
        public = segment.to_public_dict()
        return {
            "text": public["text"],
            "confidence": public["confidence"],
            "offset_seconds": start,
            "duration_seconds": max(0.0, end - start),
            "timestamp": public["timestamp"],
            "speaker": public["speaker"],
            "segment_id": public["segment_id"],
            "redaction": public["redaction"],
        }

    # ------------------------------------------------------------------------------------------ helpers
    def raw_segment_from_result(self, result: Any) -> Optional[RawSegment]:
        """Build a :class:`RawSegment` from a recognised result (``None`` when there is no speech text)."""
        text = (getattr(result, "text", "") or "").strip()
        if not text:
            return None
        offset = float(getattr(result, "offset", 0) or 0) / _TICKS_PER_SECOND
        duration = float(getattr(result, "duration", 0) or 0) / _TICKS_PER_SECOND
        return RawSegment(
            text=text,
            confidence=self.extract_confidence(result),
            start_time=offset,
            end_time=offset + duration,
            speaker=self.identify_speaker(text),
            timestamp=utc_now_iso(),
        )

    @staticmethod
    def extract_confidence(result: Any) -> Optional[float]:
        """NBest[0].Confidence from the detailed result, or ``None`` when the service did not supply one (no default)."""
        try:
            sdk = load_speech_sdk()
            properties = getattr(result, "properties", None)
            payload = properties.get(sdk.PropertyId.SpeechServiceResponse_JsonResult) if properties is not None else None
            if not payload:
                return None
            nbest = json.loads(payload).get("NBest") or []
            value = nbest[0].get("Confidence") if nbest else None
            number = float(value) if value is not None else None
            return number if number is not None and 0.0 <= number <= 1.0 else None
        except Exception:  # noqa: BLE001 - confidence is optional metadata
            return None

    def identify_speaker(self, text: str, context: Optional[str] = None) -> str:
        """Keyword heuristic ("advisor"/"client"/"unknown"). It is *not* diarization and is labelled as such."""
        lowered = (text or "").lower()
        advisor = sum(1 for marker in _ADVISOR_INDICATORS if marker in lowered)
        client = sum(1 for marker in _CLIENT_INDICATORS if marker in lowered)
        if advisor > client:
            return safe_speaker_label("advisor")
        if client > advisor:
            return safe_speaker_label("client")
        return safe_speaker_label("unknown")


class _NullPushStream:
    """Placeholder for file input (there is no push stream to close)."""

    def write(self, _pcm: bytes) -> None:  # pragma: no cover - never written
        return None

    def close(self) -> None:
        return None


__all__ = [
    "FINANCIAL_PHRASES",
    "RawSegment",
    "RecordingNoticeRequired",
    "SpeechNotConfigured",
    "SpeechServiceError",
    "SpeechStream",
    "SpeechTranscriptionAgent",
    "load_speech_sdk",
]
