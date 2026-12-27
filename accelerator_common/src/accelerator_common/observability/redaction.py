"""Denylist, scrubbers and the three-layer redaction pipeline (observability plan section 5).

Layers (all required; layer 1 is primary):

1. **By construction** - ``spans.py`` / ``metrics.py`` only accept enums and validated opaque
   IDs; no helper takes free text.
2. **Pipeline redaction (this module)** - :class:`RedactingSpanProcessor` mutates span
   attributes, span events, the span name and the status description before any exporter sees
   them; :class:`RedactingLogFilter` and :func:`redact_event_dict` do the same for logs.
   Redaction fails *closed for content*: if a rule raises, the whole attribute set is dropped.
3. **Transport / ingest controls** - the local Collector ``attributes/scrub`` processor
   (``otel-collector-config.yaml``) and APIM/App Insights settings owned by IaC.

Policy knobs (Council COND-PRIV-07 / COND-PRIV-08): ``user.id`` is only emitted when
``OBS_EMIT_PSEUDONYMOUS_USER_ID=true`` *and* it is already a 16-hex HMAC; the query HMAC only
when ``OBS_EMIT_QUERY_HMAC=true`` *and* it is a 12-hex HMAC. Both default to off.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from accelerator_common.observability.attributes import ATTRIBUTE_REGISTRY, AccelAttr

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------------------
# Denylist (keys)
# --------------------------------------------------------------------------------------

#: GenAI content keys: dropped unless sensitive-data capture is effectively on (local only).
CONTENT_KEYS = frozenset(
    {
        "gen_ai.system_instructions",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.tool.definitions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "gen_ai.prompt",
        "gen_ai.completion",
    }
)
CONTENT_PREFIXES = ("gen_ai.prompt.", "gen_ai.completion.", "gen_ai.content.")

DENY_KEYS = frozenset(
    {
        "query.text",
        "search.query",
        "iq.query",
        "accel.iq.query.text",
        "db.query.text",
        "db.statement",
        "db.cosmosdb.partition_key",
        "url.query",
        "http.query",
        "http.request.body",
        "http.response.body",
        "file.name",
        "file.path",
        "filename",
        "blob.name",
        "document.name",
        "document.title",
        "client.name",
        "client.id",
        "ssn",
        "tin",
        "dob",
        "approver_upn",
        "user.email",
        "user.name",
        "user.phone",
        "enduser.name",
        "authorization",
        "cookie",
        "set-cookie",
        "speech.text",
        "recognized_text",
    }
)
DENY_PREFIXES = (
    "advisor.transcript",
    "speech.partial",
    "speech.final",
    "account.",
    "portfolio.",
    "holdings",
    "balance",
    "upload.",
    "citation.",
    "db.query.parameter",
    "http.request.header.",
    "http.response.header.",
    "user.address",
    "payment.card",
    "auth.",
)
_DENY_KEY_RE = re.compile(
    r"(?i)(transcript|x-ms-query-source-authorization|x-ms-client-principal|x-ms-token-aad|"
    r"ocp-apim-subscription-key|x-api-key|set-cookie|connection[-_.]?string|instrumentation[-_.]?key|"
    r"(^|[._-])(token|secret|password|passwd|api[-_]?key|apikey|access[-_]?key|sas|bearer)([._-]|$))"
)
#: keys that look secret-ish but are standard, safe semconv (checked before the regex deny)
SAFE_OVERRIDES = frozenset({"gen_ai.token.type", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"})

USER_ID_KEYS = frozenset({"user.id", "enduser.id"})
QUERY_HMAC_KEY = AccelAttr.IQ_QUERY_HMAC

# Registered or standard-semconv keys that may pass the strict allow-list.
ALLOWED_EXACT = frozenset(
    {
        "error.type",
        "otel.status_code",
        "otel.status_description",
        "peer.service",
        "az.namespace",
        "exception.type",
        "exception.message",
        "exception.stacktrace",
        "exception.escaped",
        "deployment.environment",
        "network.protocol.name",
        "network.protocol.version",
        "network.transport",
        "net.peer.name",
        "net.peer.port",
        "net.host.name",
        "net.host.port",
        "server.address",
        "server.port",
        "url.scheme",
        "url.template",
        "url.full",
        "http.url",
        "http.target",
        "http.route",
        "http.scheme",
        "http.method",
        "http.status_code",
        "http.flavor",
        "http.host",
        "http.request.method",
        "http.request.resend_count",
        "http.response.status_code",
        "messaging.system",
        "messaging.destination.name",
        "messaging.operation",
        "messaging.operation.name",
        "messaging.operation.type",
        "db.system",
        "db.system.name",
        "db.operation",
        "db.operation.name",
        "db.collection.name",
        "db.namespace",
        "db.name",
    }
)
ALLOWED_PREFIXES = (
    "gen_ai.",
    "mcp.",
    "service.",
    "telemetry.",
    "cloud.",
    "process.",
    "host.",
    "container.",
    "faas.",
    "thread.",
    "code.function",
    "code.namespace",
    "code.lineno",
    "rpc.",
    "otel.",
    "db.cosmosdb.",
    "az.",
    "azure.",
    "gen_ai.",
)

# --------------------------------------------------------------------------------------
# Value scrubbers
# --------------------------------------------------------------------------------------

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_SSN_CTX_RE = re.compile(r"(?i)\b(ssn|tin|social security(?: number)?)\b([\s:=#-]*)\d{9}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_SAS_RE = re.compile(
    r"(?i)([?&;])(sig|sv|se|sp|spr|srt|ss|st|sr|skoid|sktid|skt|ske|sks|skv|access_token|id_token|refresh_token|"
    r"code|query|key|api[-_]?key|token|client_secret)=[^&\s\"';]*"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(AccountKey|SharedAccessKey|SharedAccessSignature|InstrumentationKey|ApiKey|Password|Pwd|client_secret)"
    r"\s*[=:]\s*[^;\s\"']+"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,16}\b")
_QSA_HEADER_RE = re.compile(r"(?i)x-ms-query-source-authorization\s*[:=]\s*\S+")
_FILENAME_RE = re.compile(
    r"(?i)(?<![\w])(?:[\w\-.()\[\]:\\/]+ ){0,6}[\w\-.()\[\]:\\/]+\."
    r"(?:pdf|docx?|xlsx?|pptx?|csv|txt|wav|mp3|mp4|m4a|eml|msg|zip|json|parquet)\b"
)
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
URL_KEYS = frozenset({"url.full", "http.url", "http.target", "url.original"})
MAX_VALUE_LEN = 2048

#: Free-text attribute keys that can carry arbitrary content (exception messages echo prompts,
#: transcripts, file names). They are replaced by a fixed marker unless sensitive-data capture is
#: effectively on (local only). ``exception.type`` stays so errors remain diagnosable.
FREE_TEXT_KEYS = frozenset(
    {"exception.message", "otel.status_description", "status_description", "error.message"}
)
STACKTRACE_KEYS = frozenset({"exception.stacktrace"})
FREE_TEXT_MARKER = "[REDACTED:free_text]"
_STACK_FRAME_PREFIXES = ("Traceback", "During handling", "The above exception")
_EXC_TYPE_RE = re.compile(r"^[A-Za-z_][\w.]*$")


def scrub_stacktrace(text: str) -> str:
    """Keep frames and source lines; reduce ``ExcType: message`` lines to ``ExcType: [REDACTED]``.

    Exception messages are the only free-text part of a traceback and routinely echo user content.
    """
    out: List[str] = []
    for line in text.splitlines():
        if not line.strip() or line[:1].isspace() or line.startswith(_STACK_FRAME_PREFIXES):
            out.append(scrub_text(line))
            continue
        head, sep, _ = line.partition(":")
        if _EXC_TYPE_RE.match(head):
            out.append(f"{head}: [REDACTED]" if sep else head)
        else:
            out.append("[REDACTED]")
    return "\n".join(out)


def _scrub_free_text(key: str, value: Any, policy: "RedactionPolicy", stats: Counter) -> Any:
    """Apply free-text rules for exception message / status description / stacktrace keys."""
    lowered = key.lower()
    if lowered in FREE_TEXT_KEYS and not policy.sensitive_data:
        stats["free_text"] += 1
        return FREE_TEXT_MARKER if value not in (None, "") else value
    if lowered in STACKTRACE_KEYS and isinstance(value, str) and not policy.sensitive_data:
        stats["free_text"] += 1
        return scrub_stacktrace(value)
    return _scrub_value(key, value, stats)


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        n = int(ch)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


def _card_sub(match: "re.Match[str]") -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[REDACTED:card]" if 13 <= len(digits) <= 16 and _luhn_ok(digits) else match.group(0)


def scrub_url(url: str) -> str:
    """Keep scheme/host/path; drop query string, fragment and userinfo."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[REDACTED:url]"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def scrub_text(text: str, stats: Optional[Counter] = None) -> str:
    """Apply every value scrubber. ``stats`` (optional) counts rule hits."""

    def _sub(pattern: re.Pattern[str], repl: str, rule: str, value: str) -> str:
        new, count = pattern.subn(repl, value)
        if count and stats is not None:
            stats[rule] += count
        return new

    out = text
    out = _sub(_QSA_HEADER_RE, "x-ms-query-source-authorization=[REDACTED]", "secret", out)
    out = _sub(_JWT_RE, "[REDACTED:jwt]", "jwt", out)
    out = _sub(_BEARER_RE, "Bearer [REDACTED]", "bearer", out)
    out = _sub(_SAS_RE, r"\1\2=[REDACTED]", "sas", out)
    out = _sub(_SECRET_KV_RE, lambda_secret, "secret", out)  # type: ignore[arg-type]
    out = _sub(_SSN_RE, "[REDACTED:ssn]", "ssn", out)
    out = _sub(_SSN_CTX_RE, r"\1\2[REDACTED:ssn]", "ssn", out)
    out = _sub(_EMAIL_RE, "[REDACTED:email]", "email", out)
    card_hits = [m for m in _CARD_RE.finditer(out) if _card_sub(m) != m.group(0)]
    if card_hits:
        out = _CARD_RE.sub(_card_sub, out)
        if stats is not None:
            stats["card"] += len(card_hits)
    # URLs: strip queries, then filenames in what remains
    def _url(m: re.Match[str]) -> str:
        cleaned = scrub_url(m.group(0))
        if stats is not None and cleaned != m.group(0):
            stats["url_query"] += 1
        return cleaned

    out = _URL_RE.sub(_url, out)
    out = _sub(_FILENAME_RE, "[REDACTED:filename]", "filename", out)
    if len(out) > MAX_VALUE_LEN:
        out = out[:MAX_VALUE_LEN] + "...[truncated]"
    return out


def lambda_secret(match: "re.Match[str]") -> str:  # used as a callable replacement
    return f"{match.group(1)}=[REDACTED]"


# --------------------------------------------------------------------------------------
# Policy and attribute redaction
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RedactionPolicy:
    emit_pseudonymous_user_id: bool = False
    emit_query_hmac: bool = False
    sensitive_data: bool = False  # effective value after the startup guard (local only)
    strict_allowlist: bool = True
    policy_version: str = "2026-12-p01"


_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX12 = re.compile(r"^[0-9a-f]{12}$")


def _is_denied_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in SAFE_OVERRIDES:
        return False
    if lowered in DENY_KEYS or lowered.startswith(DENY_PREFIXES):
        return True
    return bool(_DENY_KEY_RE.search(lowered))


def _is_content_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in CONTENT_KEYS or lowered.startswith(CONTENT_PREFIXES)


def _is_allowed_key(key: str) -> bool:
    if key in ATTRIBUTE_REGISTRY or key in ALLOWED_EXACT:
        return True
    return key.startswith(ALLOWED_PREFIXES)


def _scrub_value(key: str, value: Any, stats: Counter) -> Any:
    if isinstance(value, str):
        if key in URL_KEYS:
            cleaned = scrub_url(value)
            if cleaned != value:
                stats["url_query"] += 1
            return scrub_text(cleaned, stats)
        return scrub_text(value, stats)
    if isinstance(value, (list, tuple)):
        return tuple(_scrub_value(key, v, stats) for v in value)
    return value


def redact_attributes(
    attributes: Optional[Mapping[str, Any]], policy: RedactionPolicy
) -> Tuple[dict[str, Any], Counter]:
    """Return ``(clean_attributes, rule_hit_counter)``. Raises nothing the caller can't handle."""
    stats: Counter = Counter()
    clean: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        key = str(key)
        lowered = key.lower()
        # opt-in correlation values (COND-PRIV-07 / COND-PRIV-08)
        if lowered in USER_ID_KEYS:
            if policy.emit_pseudonymous_user_id and isinstance(value, str) and _HEX16.match(value):
                clean[key] = value
            else:
                stats["user_id"] += 1
            continue
        if key == QUERY_HMAC_KEY:
            if policy.emit_query_hmac and isinstance(value, str) and _HEX12.match(value):
                clean[key] = value
            else:
                stats["query_hmac"] += 1
            continue
        if _is_content_key(key):
            if not policy.sensitive_data:
                stats["denylist"] += 1
                continue
        elif _is_denied_key(key):
            stats["denylist"] += 1
            continue
        if policy.strict_allowlist and not _is_content_key(key) and not _is_allowed_key(key):
            stats["unregistered"] += 1
            continue
        clean[key] = _scrub_free_text(key, value, policy, stats)
    return clean, stats


def safe_attrs(attributes: Optional[Mapping[str, Any]], policy: Optional[RedactionPolicy] = None) -> dict[str, Any]:
    """Public helper for call sites that must build an attribute dict."""
    return redact_attributes(attributes, policy or RedactionPolicy())[0]


# --------------------------------------------------------------------------------------
# HMAC pseudonymisation (key comes from Key Vault via the caller; never from env plaintext)
# --------------------------------------------------------------------------------------


def hmac_hex(key: bytes, value: str, length: int) -> str:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()[:length]


def pseudonymize_user_id(oid: str, key: bytes) -> str:
    """HMAC-SHA-256 of the OID, truncated to 16 hex (only emitted if explicitly enabled)."""
    return hmac_hex(key, oid, 16)


def query_hmac(query: str, key: bytes) -> str:
    """Keyed HMAC-SHA-256 of a query, truncated to 12 hex (plain SHA-256 is guessable)."""
    return hmac_hex(key, query, 12)


# --------------------------------------------------------------------------------------
# Span processor (layer 2)
# --------------------------------------------------------------------------------------

RedactionSink = Callable[[str, str], None]  # (rule, action)


def _mutate_mapping(target: Any, clean: Mapping[str, Any]) -> bool:
    """Replace the content of an SDK ``BoundedAttributes`` / dict in place."""
    inner = getattr(target, "_dict", None)
    if inner is not None:
        inner.clear()
        inner.update(clean)
        return True
    if isinstance(target, dict):
        target.clear()
        target.update(clean)
        return True
    try:
        for key in list(target.keys()):
            del target[key]
        for key, value in clean.items():
            target[key] = value
        return True
    except Exception:
        return False


try:  # subclass the SDK base so provider-internal hooks such as ``_on_ending`` exist
    from opentelemetry.sdk.trace import SpanProcessor as _SpanProcessorBase
    from opentelemetry.sdk.trace.export import SpanExporter as _SpanExporterBase
except ImportError:  # pragma: no cover - the SDK is a base dependency
    _SpanProcessorBase = object  # type: ignore[assignment,misc]
    _SpanExporterBase = object  # type: ignore[assignment,misc]


class RedactingSpanProcessor(_SpanProcessorBase):  # type: ignore[valid-type,misc]
    """OpenTelemetry ``SpanProcessor`` that scrubs spans before export.

    Register it *before* any exporting processor: ``configure_azure_monitor(span_processors=[...])``
    or ``tracer_provider.add_span_processor(...)`` first. Redaction runs in ``_on_ending`` (span
    still mutable; counted) and again in ``on_end`` (idempotent safety net). Fail-closed: if
    redaction raises, the span's attributes and events are cleared.
    """

    def __init__(self, policy: Optional[RedactionPolicy] = None, sink: Optional[RedactionSink] = None) -> None:
        self._policy = policy or RedactionPolicy()
        self._sink = sink

    # SpanProcessor interface -----------------------------------------------------------
    def on_start(self, span: Any, parent_context: Any = None) -> None:  # noqa: ARG002
        return None

    def _on_ending(self, span: Any) -> None:
        self._safe_redact(span, count=True)

    def on_end(self, span: Any) -> None:
        self._safe_redact(span, count=False)

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:  # noqa: ARG002
        return True

    # internals ---------------------------------------------------------------------------
    def _safe_redact(self, span: Any, *, count: bool) -> None:
        try:
            self._redact(span, count)
        except Exception:  # fail closed for content
            logger.error("redaction.failed rule=span error=%s", "processor_error")
            self._clear(span)

    def _count(self, stats: Counter) -> None:
        if self._sink is None:
            return
        for rule, count in stats.items():
            for _ in range(count):
                self._sink(rule, "drop")

    def _redact(self, span: Any, count: bool = True) -> None:
        attributes = getattr(span, "_attributes", None)
        if attributes is not None:
            clean, stats = redact_attributes(dict(attributes), self._policy)
            if count:
                self._count(stats)
            if not _mutate_mapping(attributes, clean):
                raise RuntimeError("attributes not mutable")
        name = getattr(span, "_name", None)
        if isinstance(name, str):
            scrubbed = scrub_text(name)
            if scrubbed != name:
                span._name = scrubbed
        for event in list(getattr(span, "_events", None) or ()):
            event_attrs = getattr(event, "attributes", None)
            if event_attrs is not None:
                clean, stats = redact_attributes(dict(event_attrs), self._policy)
                if count:
                    self._count(stats)
                if not _mutate_mapping(event_attrs, clean):
                    raise RuntimeError("event attributes not mutable")
            ename = getattr(event, "name", None)
            if isinstance(ename, str):
                scrubbed = scrub_text(ename)
                if scrubbed != ename:
                    try:
                        object.__setattr__(event, "_name", scrubbed)
                    except Exception:
                        pass
        status = getattr(span, "_status", None)
        description = getattr(status, "description", None)
        if isinstance(description, str) and description:
            from opentelemetry.trace.status import Status

            if self._policy.sensitive_data:
                new_description = scrub_text(description)
            else:
                new_description = FREE_TEXT_MARKER
            if count and new_description != description and self._sink is not None:
                self._sink("free_text", "drop")
            span._status = Status(status.status_code, new_description)

    def _clear(self, span: Any) -> None:
        for holder in (getattr(span, "_attributes", None), *[getattr(e, "attributes", None) for e in getattr(span, "_events", ()) or ()]):
            if holder is not None:
                _mutate_mapping(holder, {})


class RedactingSpanExporter(_SpanExporterBase):  # type: ignore[valid-type,misc]
    """Wraps a ``SpanExporter`` so even exporters we construct ourselves only see redacted spans."""

    def __init__(self, inner: Any, policy: Optional[RedactionPolicy] = None, sink: Optional[RedactionSink] = None) -> None:
        self._inner = inner
        self._processor = RedactingSpanProcessor(policy, sink)

    def export(self, spans: Sequence[Any]) -> Any:
        for span in spans:
            self._processor.on_end(span)
        return self._inner.export(spans)

    def shutdown(self) -> None:
        return self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        flush = getattr(self._inner, "force_flush", None)
        return flush(timeout_millis) if flush else True


# --------------------------------------------------------------------------------------
# Logs (stdlib filter + structlog processor)
# --------------------------------------------------------------------------------------

_STD_LOG_ATTRS = frozenset(logging.LogRecord("x", 0, "x", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}
MSAL_OAUTH_LOGGER = "msal.oauth2cli.oauth2"
MSAL_TOKEN_RESPONSE_MARKER = "msal.token_response_malformed"
_MSAL_TOKEN_RESPONSE_PREFIX = "Token response is not in json format"


def _scrub_any(value: Any, depth: int = 0) -> Any:
    """Scrub strings AND non-string payloads (mappings, sequences, exceptions, arbitrary objects).

    Primitives (int/float/bool/None/bytes-free) pass through so ``%d`` formatting keeps working;
    everything else is rendered with ``str()`` and scrubbed.
    """
    if isinstance(value, str):
        return scrub_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 4:
        return "[REDACTED:depth]"
    if isinstance(value, Mapping):
        return {
            k: _scrub_any(v, depth + 1)
            for k, v in value.items()
            if not (isinstance(k, str) and _is_denied_key(k))
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_scrub_any(v, depth + 1) for v in value]
        return tuple(items) if isinstance(value, tuple) else items
    if isinstance(value, (bytes, bytearray)):
        return "[REDACTED:bytes]"
    try:
        return scrub_text(str(value))
    except Exception:
        return "[REDACTED:unprintable]"


class RedactingLogFilter(logging.Filter):
    """Scrub ``msg``, ``args`` and extra attributes of every record passing a handler/logger.

    Handles non-string ``msg`` (exceptions, dicts), tuple/dict ``args``, arbitrary ``extra``
    attributes and exception text (free-text exception messages are reduced to their type).
    """

    def __init__(self, policy: Optional[RedactionPolicy] = None) -> None:
        super().__init__()
        self._policy = policy or RedactionPolicy()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if (
                record.name == MSAL_OAUTH_LOGGER
                and isinstance(record.msg, str)
                and record.msg.startswith(_MSAL_TOKEN_RESPONSE_PREFIX)
            ):
                record.msg = MSAL_TOKEN_RESPONSE_MARKER
                record.args = ()
                record.exc_info = None
                record.exc_text = None
                record.stack_info = None
                record.__dict__.pop("message", None)
                for key in [key for key in record.__dict__ if key not in _STD_LOG_ATTRS]:
                    del record.__dict__[key]
                return True
            is_structlog = (
                isinstance(record.msg, dict)
                and isinstance(getattr(record, "_logger", None), logging.Logger)
                and isinstance(getattr(record, "_name", None), str)
            )
            if isinstance(record.msg, str):
                record.msg = scrub_text(record.msg)
            elif is_structlog:
                record.msg = redact_event_dict(record.msg, self._policy)
            elif record.msg is not None and not isinstance(record.msg, (bool, int, float)):
                record.msg = scrub_text(str(_scrub_any(record.msg)))
            if record.args:
                if isinstance(record.args, Mapping):
                    record.args = {k: _scrub_any(v) for k, v in record.args.items()}
                else:
                    record.args = tuple(_scrub_any(a) for a in record.args)
            for key in [k for k in record.__dict__ if k not in _STD_LOG_ATTRS]:
                if is_structlog and key == "_logger":
                    continue
                if _is_denied_key(key) or (_is_content_key(key) and not self._policy.sensitive_data):
                    del record.__dict__[key]
                elif key.lower() in FREE_TEXT_KEYS and not self._policy.sensitive_data:
                    record.__dict__[key] = FREE_TEXT_MARKER
                else:
                    record.__dict__[key] = _scrub_any(record.__dict__[key])
            if record.exc_info and record.exc_info[1] is not None:
                formatted = logging.Formatter().formatException(record.exc_info)
                record.exc_text = scrub_text(formatted) if self._policy.sensitive_data else scrub_stacktrace(formatted)
                record.exc_info = None
            elif isinstance(record.exc_text, str):
                record.exc_text = (
                    scrub_text(record.exc_text) if self._policy.sensitive_data else scrub_stacktrace(record.exc_text)
                )
            if isinstance(record.stack_info, str):
                record.stack_info = scrub_stacktrace(record.stack_info)
        except Exception:
            record.msg = "redaction.failed"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.__dict__.pop("_logger", None)
            record.__dict__.pop("_name", None)
        return True


def _scrub_arg(value: Any) -> Any:
    return _scrub_any(value)


def redact_event_dict(event_dict: dict[str, Any], policy: Optional[RedactionPolicy] = None) -> dict[str, Any]:
    """structlog-style processor body: drop denylisted keys, scrub the rest (any value type)."""
    active = policy or RedactionPolicy()
    out: dict[str, Any] = {}
    for key, value in event_dict.items():
        skey = str(key)
        if _is_denied_key(skey) or (_is_content_key(skey) and not active.sensitive_data):
            continue
        if skey.lower() in FREE_TEXT_KEYS and not active.sensitive_data:
            out[key] = FREE_TEXT_MARKER
        elif skey.lower() in ("exception", "exc_info", "stack") and isinstance(value, str) and not active.sensitive_data:
            out[key] = scrub_stacktrace(value)
        else:
            out[key] = _scrub_any(value)
    return out


def denylist_summary() -> List[str]:
    """Human-readable denylist (for the security review / docs)."""
    return sorted({*DENY_KEYS, *CONTENT_KEYS}) + [f"{p}*" for p in (*DENY_PREFIXES, *CONTENT_PREFIXES)]


def iter_rules() -> Iterable[str]:
    return ("denylist", "unregistered", "free_text", "ssn", "jwt", "bearer", "sas", "secret", "filename", "url_query", "email", "card")
