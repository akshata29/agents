"""``TraceLink`` for ``AuditApprovalRecord`` (observability plan section 5.4).

Correlation only - no content. ``current_trace_link`` never raises and never blocks: if there is no
valid span (telemetry disabled or failed) it returns an all-zero sentinel and the audit write
**still succeeds**. Telemetry failure never blocks approval *recording*; an audit write failure
blocks the *action* (``hitl.audit.write_failed``) - that rule lives in the audit store (P03-T01).
"""

from __future__ import annotations

from typing import Optional

from opentelemetry import trace
from pydantic import BaseModel, ConfigDict

ZERO_TRACE_ID = "0" * 32
ZERO_SPAN_ID = "0" * 16
ZERO_TRACEPARENT = f"00-{ZERO_TRACE_ID}-{ZERO_SPAN_ID}-00"


class TraceLink(BaseModel):
    model_config = ConfigDict(frozen=True)

    trace_id: str = ZERO_TRACE_ID  # 32 hex
    span_id: str = ZERO_SPAN_ID  # 16 hex
    traceparent: str = ZERO_TRACEPARENT  # W3C, for Span Link reconstruction on resume
    sampled: bool = False
    app: str = "unknown"
    service_version: str = "unknown"

    @property
    def is_sentinel(self) -> bool:
        return self.trace_id == ZERO_TRACE_ID


SENTINEL_TRACE_LINK = TraceLink()


def current_trace_link(app: str = "unknown", service_version: str = "unknown") -> TraceLink:
    """Read the active span context into a :class:`TraceLink` (sentinel when none)."""
    try:
        ctx = trace.get_current_span().get_span_context()
        if not ctx.is_valid:
            return TraceLink(app=app, service_version=service_version)
        sampled = bool(int(ctx.trace_flags) & 0x01)
        trace_id, span_id = f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
        return TraceLink(
            trace_id=trace_id,
            span_id=span_id,
            traceparent=f"00-{trace_id}-{span_id}-{'01' if sampled else '00'}",
            sampled=sampled,
            app=app,
            service_version=service_version,
        )
    except Exception:  # never block an approval record on telemetry
        return TraceLink(app=app, service_version=service_version)


def span_link_from(link: Optional[TraceLink]):
    """``opentelemetry.trace.Link`` for the stored request context (``None`` for a sentinel)."""
    if link is None or link.is_sentinel:
        return None
    from accelerator_common.observability.propagation import link_from_traceparent

    return link_from_traceparent(link.traceparent)
