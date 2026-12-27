"""W3C trace propagation with baggage disabled (observability plan section 1.8).

* Only ``traceparent`` / ``tracestate`` ever cross a boundary. Baggage is **off on purpose**: it
  crosses tenant and service boundaries (APIM, Foundry, hosted agents, MCP) and could carry
  identifiers.
* Browsers cannot set headers on a WebSocket upgrade, so the context travels in the **first
  application message** (``{"type": "hello", "meta": {"traceparent": "..."}}``), never in the
  URL query string (URLs are logged). :func:`extract_ws_meta` ignores every other key.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, MutableMapping, Optional

from opentelemetry import propagate, trace
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.trace import Link, SpanContext, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

BAGGAGE_ENABLED = False
ALLOWED_META_KEYS = ("traceparent", "tracestate")
_TRACEPARENT_RE = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_TRACESTATE_MAX = 512
_PROPAGATOR = TraceContextTextMapPropagator()


def configure_propagators() -> None:
    """Install the tracecontext-only propagator globally (idempotent)."""
    propagate.set_global_textmap(CompositePropagator([TraceContextTextMapPropagator()]))


def baggage_disabled() -> bool:
    """True when the active global propagator injects no ``baggage`` header."""
    carrier: Dict[str, str] = {}
    try:
        from opentelemetry import baggage

        ctx = baggage.set_baggage("accel.probe", "x")
        propagate.inject(carrier, context=ctx)
    except Exception:
        return True
    return "baggage" not in {k.lower() for k in carrier}


def inject_headers(carrier: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Inject ``traceparent``/``tracestate`` of the current span into HTTP headers."""
    _PROPAGATOR.inject(carrier)
    return carrier


def inject_ws_meta(meta: Optional[MutableMapping[str, str]] = None) -> Dict[str, str]:
    """Return a ``meta`` dict for a WebSocket/Web PubSub envelope carrying only trace context."""
    out: Dict[str, str] = dict(meta or {})
    for key in list(out):
        if key not in ALLOWED_META_KEYS:
            del out[key]
    _PROPAGATOR.inject(out)
    return {k: v for k, v in out.items() if k in ALLOWED_META_KEYS}


def parse_traceparent(value: Optional[str]) -> Optional[SpanContext]:
    """Validate a ``traceparent`` string; ``None`` if malformed or all-zero."""
    if not isinstance(value, str):
        return None
    match = _TRACEPARENT_RE.match(value.strip().lower())
    if not match:
        return None
    trace_id, span_id, flags = match.groups()
    if int(trace_id, 16) == 0 or int(span_id, 16) == 0:
        return None
    return SpanContext(
        trace_id=int(trace_id, 16),
        span_id=int(span_id, 16),
        is_remote=True,
        trace_flags=TraceFlags(int(flags, 16) & 0x01),
    )


def extract_ws_meta(message: Optional[Mapping[str, Any]]) -> Optional[SpanContext]:
    """Extract the sender's span context from ``message["meta"]`` (everything else ignored)."""
    meta = (message or {}).get("meta") if isinstance(message, Mapping) else None
    if not isinstance(meta, Mapping):
        return None
    return parse_traceparent(meta.get("traceparent") if isinstance(meta.get("traceparent"), str) else None)


def link_from_ws_message(message: Optional[Mapping[str, Any]]) -> Optional[Link]:
    """A span ``Link`` (not a parent) to the sender context, per the per-message WS design."""
    ctx = extract_ws_meta(message)
    return Link(ctx) if ctx is not None else None


def link_from_traceparent(traceparent: Optional[str]) -> Optional[Link]:
    """Link used when resuming after a restart / HITL wait (new trace + link to stored context)."""
    ctx = parse_traceparent(traceparent)
    return Link(ctx) if ctx is not None else None


def current_traceparent() -> Optional[str]:
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{int(ctx.trace_flags) & 0x01:02x}"
