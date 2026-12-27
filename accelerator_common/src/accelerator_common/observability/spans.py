"""Typed span helpers S1-S12 (observability plan section 2.1).

Every helper wraps ``tracer.start_as_current_span`` and accepts only enums/literals plus validated
opaque identifiers, so call sites cannot attach free-form strings: this is the structural PII
control (redaction layer 1). Enum arguments are coerced through the attribute registry (unknown ->
``other``); opaque IDs must match ``[A-Za-z0-9_-]{1,64}`` or they are dropped.

* S1 ``invoke_agent`` and S3 ``execute_tool`` are emitted by MAF; :func:`agent_span` /
  :func:`tool_span` exist only for non-MAF code paths and carry the same semconv names.
* S2 ``invoke_workflow {accel.workflow.name}`` is guaranteed by :func:`workflow_span`; MAF's own
  workflow span nests under it.
* S5 ``hitl.approval_gate`` is two short spans (requested / decided), never one span held open
  across the human wait; the decided span carries a Link to the requested context.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, Optional

from opentelemetry import trace
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode

from accelerator_common.observability.attributes import OTHER, AccelAttr, coerce_enum, coerce_workflow_name, register_workflow_name

INSTRUMENTATION_NAME = "accelerator_common"
_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
A = AccelAttr


def _tracer() -> trace.Tracer:
    return trace.get_tracer(INSTRUMENTATION_NAME)


def _workflow_name(name: str) -> str:
    return coerce_workflow_name(name)


def _opaque(value: Optional[str]) -> Optional[str]:
    return value if value and _OPAQUE_ID_RE.match(value) else None


def _put(attrs: Dict[str, Any], key: str, value: Any) -> None:
    if value is not None:
        attrs[key] = value


def normalize_error_type(exc: BaseException) -> str:
    """Exception class name only (never the message)."""
    name = type(exc).__name__
    return name if _OPAQUE_ID_RE.match(name) else "Exception"


def mark_error(span: Span, exc: Optional[BaseException] = None, error_type: Optional[str] = None) -> None:
    """Set span status ERROR with ``error.type`` (no message text)."""
    etype = error_type or (normalize_error_type(exc) if exc is not None else "error")
    span.set_attribute(A.ERROR_TYPE, etype)
    span.set_status(Status(StatusCode.ERROR))


@contextmanager
def _span(name: str, kind: SpanKind, attrs: Mapping[str, Any], links: Optional[list[Link]] = None) -> Iterator[Span]:
    with _tracer().start_as_current_span(
        name, kind=kind, attributes=dict(attrs), links=links or None, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except BaseException as exc:
            mark_error(span, exc)
            raise


def workflow_span(
    workflow: str, *, app: str, run_id: Optional[str] = None, resumed: bool = False, checkpoint_id: Optional[str] = None
):
    """S2 ``invoke_workflow {accel.workflow.name}`` (kind internal)."""
    wf = _workflow_name(workflow)
    attrs: Dict[str, Any] = {
        A.GEN_AI_OPERATION: "invoke_workflow",
        A.WORKFLOW_NAME: wf,
        A.APP: coerce_enum(A.APP, app),
        A.WORKFLOW_RESUMED: bool(resumed),
    }
    _put(attrs, A.WORKFLOW_RUN_ID, _opaque(run_id))
    _put(attrs, A.CHECKPOINT_ID, _opaque(checkpoint_id))
    return _span(f"invoke_workflow {wf}", SpanKind.INTERNAL, attrs)


def set_workflow_outcome(span: Span, outcome: str) -> None:
    span.set_attribute(A.WORKFLOW_OUTCOME, coerce_enum(A.WORKFLOW_OUTCOME, outcome))


def agent_span(agent_name: str, *, app: str, model_role: str, model: Optional[str] = None, remote: bool = False):
    """S1 ``invoke_agent`` for non-MAF paths (agent name must be a code constant)."""
    name = agent_name if _OPAQUE_ID_RE.match(agent_name) else OTHER
    attrs: Dict[str, Any] = {
        A.GEN_AI_OPERATION: "invoke_agent",
        A.GEN_AI_AGENT_NAME: name,
        A.APP: coerce_enum(A.APP, app),
        A.MODEL_ROLE: coerce_enum(A.MODEL_ROLE, model_role),
    }
    _put(attrs, A.GEN_AI_REQUEST_MODEL, _opaque(model.replace(".", "_") if model else None) and model)
    return _span(f"invoke_agent {name}", SpanKind.CLIENT if remote else SpanKind.INTERNAL, attrs)


def tool_span(tool_name: str, *, app: str, approval_mode: str, tool_type: str = "function"):
    """S3 ``execute_tool`` for non-MAF paths (registered tool names only)."""
    name = tool_name if _OPAQUE_ID_RE.match(tool_name) else OTHER
    attrs = {
        A.GEN_AI_OPERATION: "execute_tool",
        A.GEN_AI_TOOL_NAME: name,
        A.GEN_AI_TOOL_TYPE: coerce_enum(A.GEN_AI_TOOL_TYPE, tool_type),
        A.TOOL_APPROVAL_MODE: coerce_enum(A.TOOL_APPROVAL_MODE, approval_mode),
        A.APP: coerce_enum(A.APP, app),
    }
    return _span(f"execute_tool {name}", SpanKind.INTERNAL, attrs)


def query_length_bucket(length: int) -> str:
    """Substitute for query text: the bucket only."""
    if length < 64:
        return "<64"
    if length < 256:
        return "<256"
    if length < 1024:
        return "<1024"
    return ">=1024"


def iq_retrieve_span(
    kind: str,
    backend: str,
    *,
    app: str,
    query_length: int = 0,
    knowledge_base: Optional[str] = None,
    fallback: bool = False,
    fallback_from: Optional[str] = None,
    fallback_reason: Optional[str] = None,
    acl_mode: Optional[str] = None,
):
    """S4 ``iq.retrieve {accel.iq.kind}`` (kind client). The query text is never an argument."""
    k = coerce_enum(A.IQ_KIND, kind)
    attrs: Dict[str, Any] = {
        A.IQ_KIND: k,
        A.IQ_BACKEND: coerce_enum(A.IQ_BACKEND, backend),
        A.IQ_FALLBACK: bool(fallback),
        A.IQ_QUERY_LENGTH_BUCKET: query_length_bucket(query_length),
        A.APP: coerce_enum(A.APP, app),
    }
    _put(attrs, A.IQ_KNOWLEDGE_BASE, _opaque(knowledge_base))
    if fallback:
        _put(attrs, A.IQ_FALLBACK_FROM, coerce_enum(A.IQ_FALLBACK_FROM, fallback_from) if fallback_from else None)
        _put(attrs, A.IQ_FALLBACK_REASON, coerce_enum(A.IQ_FALLBACK_REASON, fallback_reason) if fallback_reason else None)
    _put(attrs, A.IQ_ACL_MODE, coerce_enum(A.IQ_ACL_MODE, acl_mode) if acl_mode else None)
    return _span(f"iq.retrieve {k}", SpanKind.CLIENT, attrs)


def set_iq_outcome(span: Span, outcome: str, *, results: Optional[int] = None, citations: Optional[int] = None) -> None:
    span.set_attribute(A.IQ_OUTCOME, coerce_enum(A.IQ_OUTCOME, outcome))
    if results is not None:
        span.set_attribute(A.IQ_RESULTS_COUNT, int(results))
    if citations is not None:
        span.set_attribute(A.IQ_CITATIONS_COUNT, int(citations))


def hitl_gate_span(
    phase: str,
    kind: str,
    *,
    app: str,
    approval_id: Optional[str] = None,
    audit_record_id: Optional[str] = None,
    decision: Optional[str] = None,
    session_binding: str = "ok",
    payload_sha256: Optional[str] = None,
    wait_seconds: Optional[float] = None,
    requested_link: Optional[Link] = None,
):
    """S5 ``hitl.approval_gate``. ``decided`` starts a *new* trace linked to the requested span."""
    ph = coerce_enum(A.HITL_PHASE, phase)
    attrs: Dict[str, Any] = {
        A.HITL_PHASE: ph,
        A.HITL_KIND: coerce_enum(A.HITL_KIND, kind),
        A.APP: coerce_enum(A.APP, app),
        A.HITL_SESSION_BINDING: coerce_enum(A.HITL_SESSION_BINDING, session_binding),
    }
    _put(attrs, A.HITL_APPROVAL_ID, _opaque(approval_id))
    _put(attrs, A.HITL_AUDIT_RECORD_ID, _opaque(audit_record_id))
    if ph == "decided":
        _put(attrs, A.HITL_DECISION, coerce_enum(A.HITL_DECISION, decision) if decision else None)
        _put(attrs, A.HITL_WAIT_SECONDS, float(wait_seconds) if wait_seconds is not None else None)
    if payload_sha256 and re.fullmatch(r"[0-9a-f]{64}", payload_sha256):
        attrs[A.HITL_PAYLOAD_SHA256] = payload_sha256
    kind_ = SpanKind.SERVER if ph == "decided" else SpanKind.INTERNAL
    links = [requested_link] if requested_link is not None else None
    return _span("hitl.approval_gate", kind_, attrs, links)


def mcp_span(
    method: str, server_alias: str, *, app: str, auth: str, side: str = "client", tool_name: Optional[str] = None
):
    """S6 ``mcp.streamable_http {mcp.method.name}`` (client in apps, server in mcp_servers)."""
    m = method if method in {"initialize", "tools/list", "tools/call", "ping"} else (
        "notifications" if method.startswith("notifications") else "other"
    )
    attrs: Dict[str, Any] = {
        A.MCP_METHOD: m,
        A.MCP_SERVER_ALIAS: coerce_enum(A.MCP_SERVER_ALIAS, server_alias),
        A.MCP_AUTH: coerce_enum(A.MCP_AUTH, auth),
        A.APP: coerce_enum(A.APP, app),
    }
    _put(attrs, A.GEN_AI_TOOL_NAME, tool_name if tool_name and _OPAQUE_ID_RE.match(tool_name) else None)
    return _span(f"mcp.streamable_http {m}", SpanKind.CLIENT if side == "client" else SpanKind.SERVER, attrs)


def ws_session_span(endpoint: str, *, app: str):
    """S7 ``ws.session`` (long-lived, kind server)."""
    return _span("ws.session", SpanKind.SERVER, {A.WS_ENDPOINT: coerce_enum(A.WS_ENDPOINT, endpoint), A.APP: coerce_enum(A.APP, app)})


def ws_message_span(endpoint: str, *, app: str, sender: Optional[Link] = None):
    """S7 ``ws.message``: child of the session, *linked* (not parented) to the sender context."""
    return _span(
        "ws.message", SpanKind.INTERNAL,
        {A.WS_ENDPOINT: coerce_enum(A.WS_ENDPOINT, endpoint), A.APP: coerce_enum(A.APP, app)},
        [sender] if sender is not None else None,
    )


def webpubsub_publish_span(hub: str, *, app: str):
    """S8 ``webpubsub.publish`` (kind producer); ``hub`` must be a bounded registry alias."""
    return _span(
        "webpubsub.publish", SpanKind.PRODUCER,
        {A.MESSAGING_SYSTEM: "azure.webpubsub", A.MESSAGING_DESTINATION: hub if _OPAQUE_ID_RE.match(hub) else OTHER, A.APP: coerce_enum(A.APP, app)},
    )


def speech_session_span(locale: str, *, app: str = "advisor"):
    """S9 ``speech.recognize.session``; no text, only locale/auth and (later) numeric counts."""
    return _span(
        "speech.recognize.session", SpanKind.INTERNAL,
        {A.SPEECH_LOCALE: coerce_enum(A.SPEECH_LOCALE, locale), A.SPEECH_AUTH: "entra", A.APP: coerce_enum(A.APP, app)},
    )


def insight_span(insight_kind: str, *, app: str = "advisor", pii_entities: Optional[int] = None):
    """S10 ``advisor.insight.generate``."""
    attrs: Dict[str, Any] = {A.INSIGHT_KIND: coerce_enum(A.INSIGHT_KIND, insight_kind), A.APP: coerce_enum(A.APP, app)}
    _put(attrs, A.PII_ENTITIES_COUNT, int(pii_entities) if pii_entities is not None else None)
    return _span("advisor.insight.generate", SpanKind.INTERNAL, attrs)


def hosted_agent_span(protocol: str, *, app: str, agent_version: Optional[str] = None):
    """S12 ``responses.hosted_agent`` (app -> Foundry hosted agent)."""
    attrs: Dict[str, Any] = {A.HOSTED_PROTOCOL: coerce_enum(A.HOSTED_PROTOCOL, protocol), A.APP: coerce_enum(A.APP, app)}
    _put(attrs, A.HOSTED_AGENT_VERSION, _opaque(agent_version))
    return _span("responses.hosted_agent", SpanKind.CLIENT, attrs)


#: S11 (Cosmos/Blob/Search/Foundry SDK client spans) comes from azure-core tracing; no helper.
SPAN_CATALOG = {
    "S1": "invoke_agent", "S2": "invoke_workflow", "S3": "execute_tool", "S4": "iq.retrieve",
    "S5": "hitl.approval_gate", "S6": "mcp.streamable_http", "S7": "ws.session", "S8": "webpubsub.publish",
    "S9": "speech.recognize.session", "S10": "advisor.insight.generate", "S11": "azure-sdk", "S12": "responses.hosted_agent",
}
