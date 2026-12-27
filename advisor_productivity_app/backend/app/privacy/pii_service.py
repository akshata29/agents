"""Managed PII redaction service (P02-T04, COND-PRIV-02): Azure AI Language + deterministic validators.

``PiiRedactionService.redact_text`` is the **only** producer of :class:`~app.privacy.redacted.RedactedText`.
Every LLM-facing agent in this app consumes that type, so the order is enforced by construction:

    Speech (raw text, in memory only) -> PiiRedactionService -> RedactedText -> LLM agents / state / logs

How a redaction is produced
---------------------------
1. The deterministic validators (:mod:`app.privacy.validators`) scan the *whole* text.
2. The text is split at whitespace into bounded chunks (<= ``MAX_DOC_CHARS`` characters, <= ``MAX_DOCS_PER_REQUEST``
   documents per call) and sent to **Azure AI Language** ``recognize_pii_entities`` using a Microsoft Entra
   credential (no key), with ``disable_service_logs=True`` and ``UnicodeCodePoint`` offsets so spans index Python
   strings directly.
3. Managed entity spans and validator spans are unioned and replaced with category tokens.
4. A residual scan re-runs the validators on the result; any remaining match is a quarantine.

Fail-closed
-----------
Missing endpoint/credential, timeout, auth failure, network failure, a service ``DocumentError``, a truncation
warning, malformed offsets or a residual match all raise :class:`PiiRedactionDenied` (stable reason code, never
content). Callers drop the segment / return a quarantine response; raw text is never forwarded.

The regex-only path exists **only** as an explicit local-development fallback
(``PII_ALLOW_LOCAL_DEV_FALLBACK=true``, refused by settings in any production-like process). Its output is
labelled ``local_dev_regex`` and is never reported as managed-service success.

Nothing in this module logs or returns the text it handles; log fields are reason codes and exception type names.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Sequence, Tuple

import structlog

from .redacted import (
    REASON_AUTH,
    REASON_INVALID_INPUT,
    REASON_NOT_CONFIGURED,
    REASON_RESIDUAL,
    REASON_SERVICE_ERROR,
    REASON_TIMEOUT,
    REASON_TRUNCATED,
    REASON_UNREACHABLE,
    SOURCE_LOCAL_DEV,
    SOURCE_MANAGED,
    PiiRedactionDenied,
    RedactedSegment,
    RedactedText,
    issue_redacted_text,
    safe_speaker_label,
)
from .validators import (
    Span,
    apply_spans,
    contains_pii,
    find_pii_spans,
    map_managed_category,
    merge_spans,
)

logger = structlog.get_logger(__name__)

#: The service limit is 5,120 text elements per document; stay well below it.
MAX_DOC_CHARS = 4500
#: ``recognize_pii_entities`` accepts at most 5 documents per request.
MAX_DOCS_PER_REQUEST = 5
#: Characters shared by consecutive windows so a multi-word entity cut at a window edge is still seen whole.
CHUNK_OVERLAP_CHARS = 200
_STRING_INDEX_TYPE = "UnicodeCodePoint"
_WS = re.compile(r"\s")


@dataclass(frozen=True)
class PiiStatus:
    """Content-free readiness summary for ``/health`` (never carries endpoints or text)."""

    mode: str  # managed | managed_with_local_dev_fallback | local_dev_regex | unavailable
    reason: Optional[str] = None

    @property
    def ready(self) -> bool:
        return self.mode != "unavailable"

    @property
    def managed(self) -> bool:
        return self.mode in ("managed", "managed_with_local_dev_fallback")

    def to_dict(self) -> dict:
        return {"mode": self.mode, "ready": self.ready, "managed": self.managed, "reason": self.reason}


def _chunk_ranges(
    text: str, max_chars: int = MAX_DOC_CHARS, overlap: int = CHUNK_OVERLAP_CHARS
) -> List[Tuple[int, int]]:
    """Split ``text`` into ``(start, end)`` windows of <= ``max_chars`` cut at whitespace when possible.

    Consecutive windows overlap by up to ``overlap`` characters so an entity that straddles a cut (for example a
    two-word name split at the space between its words) is still presented to the managed service whole in at least
    one window. The spans from overlapping windows are unioned, so an overlap can only ever redact *more*.
    """
    overlap = max(0, min(int(overlap), max_chars // 4))
    ranges: List[Tuple[int, int]] = []
    position, length = 0, len(text)
    while position < length:
        end = min(position + max_chars, length)
        if end < length:
            cut = max(
                text.rfind(" ", position, end),
                text.rfind("\n", position, end),
                text.rfind("\t", position, end),
            )
            if cut > position + max_chars // 2:
                end = cut + 1
        ranges.append((position, end))
        if end >= length:
            break
        next_start = end - overlap
        if overlap:
            boundary = _WS.search(text, next_start, min(length, next_start + 64))
            if boundary is not None:
                next_start = boundary.end()  # start the overlap on a word boundary, never mid-word
        position = max(position + 1, min(next_start, end))
    return ranges


def _classify_exception(exc: BaseException) -> str:
    """Map an SDK/transport exception to a stable reason code without reading its message."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return REASON_TIMEOUT
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    if name in ("ClientAuthenticationError", "CredentialUnavailableError") or status in (401, 403):
        return REASON_AUTH
    if name in ("ServiceRequestError", "ServiceResponseError", "ClientConnectorError", "ConnectionError"):
        return REASON_UNREACHABLE
    return REASON_SERVICE_ERROR


class PiiRedactionService:
    """Issues :class:`RedactedText` or raises :class:`PiiRedactionDenied`. See the module docstring."""

    def __init__(
        self,
        client: Optional[Any] = None,
        *,
        allow_local_dev_fallback: bool = False,
        timeout_seconds: float = 15.0,
        language: str = "en",
        allowed_categories: Iterable[str] = (),
        max_concurrency: int = 4,
        unavailable_reason: Optional[str] = None,
    ) -> None:
        self._client = client
        self._allow_local_dev_fallback = bool(allow_local_dev_fallback)
        self._timeout = float(timeout_seconds)
        self._language = (language or "en").split("-")[0].lower() or "en"
        self._allowed = frozenset(str(c).strip().lower() for c in allowed_categories if str(c).strip())
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._unavailable_reason = unavailable_reason or REASON_NOT_CONFIGURED
        self._fallback_warned = False
        self.counters = {"redacted": 0, "denied": 0, "fallback": 0}

    # ------------------------------------------------------------------------------------------ factory
    @classmethod
    def from_settings(cls, settings: Any, async_credential: Optional[Any]) -> "PiiRedactionService":
        """Build the managed client from keyless settings; otherwise an explicitly unavailable/dev service."""
        endpoint = getattr(settings, "language_endpoint", None)
        fallback = bool(getattr(settings, "pii_allow_local_dev_fallback", False))
        options = dict(
            allow_local_dev_fallback=fallback,
            timeout_seconds=getattr(settings, "pii_request_timeout_seconds", 15.0),
            language=getattr(settings, "azure_speech_language", "en"),
            allowed_categories=getattr(settings, "pii_allowed_categories", ()) or (),
        )
        if not endpoint:
            return cls(None, unavailable_reason=REASON_NOT_CONFIGURED, **options)
        if async_credential is None:
            return cls(None, unavailable_reason=REASON_AUTH, **options)

        from accelerator_common.identity.credentials import require_keyless_credential

        require_keyless_credential(async_credential, component="advisor-language-pii")
        from azure.ai.textanalytics.aio import TextAnalyticsClient

        client = TextAnalyticsClient(endpoint=endpoint, credential=async_credential)
        return cls(client, **options)

    # ------------------------------------------------------------------------------------------ status
    @property
    def status(self) -> PiiStatus:
        if self._client is not None:
            return PiiStatus("managed_with_local_dev_fallback" if self._allow_local_dev_fallback else "managed")
        if self._allow_local_dev_fallback:
            return PiiStatus("local_dev_regex", "managed_service_not_configured")
        return PiiStatus("unavailable", self._unavailable_reason)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        close = getattr(client, "close", None)
        if callable(close):
            try:
                result = close()
                if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                    await result
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.debug("pii.close_failed", error_type=type(exc).__name__)

    # ------------------------------------------------------------------------------------------ redaction
    async def redact_text(self, text: str) -> RedactedText:
        """Redact ``text``; the result is safe to give to an LLM. Raises :class:`PiiRedactionDenied` otherwise."""
        if not isinstance(text, str):
            raise PiiRedactionDenied(REASON_INVALID_INPUT)
        if not text.strip():
            return RedactedText.empty()

        spans: List[Span] = list(find_pii_spans(text))
        source = SOURCE_MANAGED
        if self._client is not None:
            try:
                spans += await self._managed_spans(text)
            except PiiRedactionDenied as exc:
                if not self._allow_local_dev_fallback:
                    self.counters["denied"] += 1
                    raise
                self._note_fallback(exc.reason)
                source = SOURCE_LOCAL_DEV
        elif self._allow_local_dev_fallback:
            self._note_fallback(self._unavailable_reason)
            source = SOURCE_LOCAL_DEV
        else:
            self.counters["denied"] += 1
            raise PiiRedactionDenied(self._unavailable_reason)

        redacted, counts = apply_spans(text, merge_spans(spans))
        if contains_pii(redacted):  # residual scan: belt and braces over the union of both detectors
            self.counters["denied"] += 1
            raise PiiRedactionDenied(REASON_RESIDUAL)
        self.counters["redacted"] += 1
        return issue_redacted_text(redacted, counts, source)

    async def redact_segments(self, segments: Sequence[Any]) -> List[RedactedSegment]:
        """Redact transcript segments (dicts or objects with ``text``); all-or-nothing, order preserved."""
        out: List[RedactedSegment] = []
        for index, segment in enumerate(segments or []):
            get = segment.get if isinstance(segment, dict) else (lambda k, d=None, s=segment: getattr(s, k, d))
            raw = get("text", "")
            redacted = await self.redact_text(raw if isinstance(raw, str) else "")
            out.append(
                RedactedSegment(
                    text=redacted,
                    speaker=safe_speaker_label(get("speaker", "unknown")),
                    timestamp=_opt_str(get("timestamp")),
                    confidence=_opt_float(get("confidence")),
                    start_time=_opt_float(get("start_time")),
                    end_time=_opt_float(get("end_time")),
                    segment_id=_opt_str(get("segment_id")) or f"seg-{index}",
                )
            )
        return out

    # ------------------------------------------------------------------------------------------ internals
    def _note_fallback(self, reason: str) -> None:
        self.counters["fallback"] += 1
        if not self._fallback_warned:
            self._fallback_warned = True
            logger.warning("pii.local_dev_fallback_active", reason=reason, label=SOURCE_LOCAL_DEV)

    async def _managed_spans(self, text: str) -> List[Span]:
        ranges = _chunk_ranges(text)
        batches = [ranges[i : i + MAX_DOCS_PER_REQUEST] for i in range(0, len(ranges), MAX_DOCS_PER_REQUEST)]
        results = await asyncio.gather(*(self._run_batch(text, batch) for batch in batches))
        return [span for batch_spans in results for span in batch_spans]

    async def _run_batch(self, text: str, batch: Sequence[Tuple[int, int]]) -> List[Span]:
        from azure.ai.textanalytics import TextDocumentInput

        documents = [
            TextDocumentInput(id=str(index), text=text[start:end], language=self._language)
            for index, (start, end) in enumerate(batch)
        ]
        try:
            async with self._semaphore:
                results = await asyncio.wait_for(
                    self._client.recognize_pii_entities(
                        documents,
                        disable_service_logs=True,
                        string_index_type=_STRING_INDEX_TYPE,
                    ),
                    timeout=self._timeout,
                )
        except PiiRedactionDenied:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped to a content-free reason code (cancellation propagates)
            reason = _classify_exception(exc)
            logger.warning("pii.managed_call_failed", reason=reason, error_type=type(exc).__name__)
            raise PiiRedactionDenied(reason) from None

        if not isinstance(results, (list, tuple)) or len(results) != len(batch):
            raise PiiRedactionDenied(REASON_SERVICE_ERROR)
        spans: List[Span] = []
        for result, (start, end) in zip(results, batch):
            if getattr(result, "is_error", False):
                logger.warning("pii.document_error", code=str(getattr(getattr(result, "error", None), "code", "")))
                raise PiiRedactionDenied(REASON_SERVICE_ERROR)
            for warning in getattr(result, "warnings", None) or []:
                if "truncat" in str(getattr(warning, "code", "")).lower():
                    raise PiiRedactionDenied(REASON_TRUNCATED)
            for entity in getattr(result, "entities", None) or []:
                if str(getattr(entity, "category", "")).strip().lower() in self._allowed:
                    continue
                offset, length = getattr(entity, "offset", None), getattr(entity, "length", None)
                if not isinstance(offset, int) or not isinstance(length, int) or offset < 0 or length <= 0:
                    raise PiiRedactionDenied(REASON_SERVICE_ERROR)
                if offset + length > end - start:
                    raise PiiRedactionDenied(REASON_SERVICE_ERROR)
                spans.append(
                    Span(start + offset, start + offset + length, map_managed_category(getattr(entity, "category", "")))
                )
        return spans


def _opt_str(value: Any) -> Optional[str]:
    return str(value) if value not in (None, "") else None


def _opt_float(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


__all__ = [
    "CHUNK_OVERLAP_CHARS",
    "MAX_DOCS_PER_REQUEST",
    "MAX_DOC_CHARS",
    "PiiRedactionService",
    "PiiStatus",
]
