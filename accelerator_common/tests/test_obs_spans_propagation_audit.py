"""P01-T03: span helpers S1-S12, propagation (baggage off, WS first-message), audit TraceLink, shims."""

from __future__ import annotations

import warnings

import pytest
from opentelemetry import baggage, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from accelerator_common.observability import (
    ObservabilityService,
    RedactingSpanProcessor,
    TraceLink,
    current_trace_link,
    get_telemetry,
)
from accelerator_common.observability import propagation, spans
from accelerator_common.observability.audit_link import SENTINEL_TRACE_LINK, span_link_from
from accelerator_common.observability.attributes import ATTRIBUTE_REGISTRY, coerce_enum, register_workflow_name, WORKFLOW_NAMES


@pytest.fixture
def tracing(monkeypatch: pytest.MonkeyPatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(RedactingSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(spans.trace, "get_tracer", lambda name: provider.get_tracer(name))
    return exporter


def test_workflow_span_s2_name_and_attrs(tracing) -> None:
    with spans.workflow_span("deep_research", app="deep_research", run_id="run-123", resumed=True) as s:
        spans.set_workflow_outcome(s, "completed")
    span = tracing.get_finished_spans()[0]
    assert span.name == "invoke_workflow deep_research"
    assert span.attributes["gen_ai.operation.name"] == "invoke_workflow"
    assert span.attributes["accel.workflow.resumed"] is True and span.attributes["accel.workflow.outcome"] == "completed"
    assert span.attributes["accel.workflow.run_id"] == "run-123"


def test_free_text_cannot_become_span_content(tracing) -> None:
    with spans.workflow_span("Client Jane Doe SSN 123-45-6789", app="finagent", run_id="not an id with spaces!"):
        pass
    span = tracing.get_finished_spans()[0]
    assert span.name == "invoke_workflow other"
    assert "accel.workflow.run_id" not in span.attributes
    assert "123-45-6789" not in str(dict(span.attributes)) + span.name


def test_iq_retrieve_span_s4_and_fallback_sibling(tracing) -> None:
    with spans.workflow_span("deep_research", app="deep_research"):
        with spans.iq_retrieve_span("web_iq", "web_iq_rest", app="deep_research", query_length=500) as s:
            spans.set_iq_outcome(s, "error", results=0)
        with spans.iq_retrieve_span(
            "web_iq", "tavily", app="deep_research", query_length=500, fallback=True, fallback_from="web_iq_rest", fallback_reason="timeout"
        ) as s2:
            spans.set_iq_outcome(s2, "fallback", results=3, citations=2)
    done = {s.attributes.get("accel.iq.backend"): s for s in tracing.get_finished_spans() if s.name.startswith("iq.retrieve")}
    assert done["web_iq_rest"].attributes["accel.iq.query.length_bucket"] == "<1024"
    fb = done["tavily"]
    assert fb.attributes["accel.iq.fallback"] is True and fb.attributes["accel.iq.fallback_reason"] == "timeout"
    assert fb.attributes["accel.iq.fallback_from"] == "web_iq_rest"
    assert "accel.iq.query.text" not in fb.attributes
    assert done["web_iq_rest"].parent.span_id == fb.parent.span_id  # siblings


def test_hitl_gate_two_short_spans_with_link(tracing) -> None:
    with spans.hitl_gate_span("requested", "plan_approval", app="finagent", approval_id="appr-1") as req:
        link = trace.Link(req.get_span_context())
    with spans.hitl_gate_span(
        "decided", "plan_approval", app="finagent", approval_id="appr-1", decision="approved", wait_seconds=3600.5,
        payload_sha256="a" * 64, requested_link=link,
    ):
        pass
    requested, decided = tracing.get_finished_spans()
    assert requested.attributes["accel.hitl.phase"] == "requested" and decided.attributes["accel.hitl.phase"] == "decided"
    assert decided.links and decided.links[0].context.span_id == requested.context.span_id
    assert decided.attributes["accel.hitl.decision"] == "approved" and decided.attributes["accel.hitl.wait.seconds"] == 3600.5
    assert "user.id" not in decided.attributes  # COND-PRIV-07: not emitted by default


def test_span_error_marks_status_without_message(tracing) -> None:
    with pytest.raises(ValueError):
        with spans.mcp_span("tools/call", "yahoo_finance", app="finagent", auth="entra_jwt", tool_name="get_quote"):
            raise ValueError("secret detail 123-45-6789")
    span = tracing.get_finished_spans()[0]
    assert span.attributes["error.type"] == "ValueError" and span.status.status_code == trace.StatusCode.ERROR
    assert "123-45-6789" not in str(span.status.description) and not span.events


def test_other_helpers_emit_registered_attributes_only(tracing) -> None:
    with spans.ws_session_span("agent_ws", app="finagent"):
        with spans.ws_message_span("agent_ws", app="finagent"):
            pass
    with spans.webpubsub_publish_span("progress", app="finagent"):
        pass
    with spans.speech_session_span("en-US"):
        pass
    with spans.insight_span("sentiment", pii_entities=2):
        pass
    with spans.hosted_agent_span("responses", app="hosted", agent_version="3"):
        pass
    with spans.agent_span("planner", app="finagent", model_role="planner", model="gpt-5.4"):
        pass
    with spans.tool_span("get_quote", app="finagent", approval_mode="never_require"):
        pass
    names = {s.name for s in tracing.get_finished_spans()}
    assert {"ws.session", "ws.message", "webpubsub.publish", "speech.recognize.session", "advisor.insight.generate",
            "responses.hosted_agent", "invoke_agent planner", "execute_tool get_quote"} <= names
    for s in tracing.get_finished_spans():
        for key in s.attributes:
            assert key in ATTRIBUTE_REGISTRY, f"{key} emitted but not registered"


def test_workflow_name_registry_budget() -> None:
    before = set(WORKFLOW_NAMES)
    try:
        for i in range(20):
            try:
                register_workflow_name(f"wf_{i}")
            except ValueError:
                break
        assert len(WORKFLOW_NAMES) <= 12
        with pytest.raises(ValueError):
            register_workflow_name("bad name!")
    finally:
        WORKFLOW_NAMES.clear()
        WORKFLOW_NAMES.update(before)
    assert coerce_enum("accel.run_kind", "redteam") == "redteam" and coerce_enum("accel.run_kind", "xx") == "other"


# ---- propagation -----------------------------------------------------------------------------


def test_baggage_is_never_propagated() -> None:
    propagation.configure_propagators()
    assert propagation.BAGGAGE_ENABLED is False and propagation.baggage_disabled()
    ctx = baggage.set_baggage("user", "pat")
    carrier: dict[str, str] = {}
    from opentelemetry import propagate

    propagate.inject(carrier, context=ctx)
    assert "baggage" not in carrier


def test_ws_meta_roundtrip_only_traceparent_survives(tracing) -> None:
    with spans.ws_session_span("agent_ws", app="finagent") as span:
        meta = propagation.inject_ws_meta({"traceparent": "stale", "authorization": "Bearer x", "user": "pat"})
    assert set(meta) <= {"traceparent", "tracestate"} and "traceparent" in meta
    ctx = propagation.extract_ws_meta({"type": "hello", "meta": {**meta, "baggage": "k=v", "x-ms-client-principal": "p"}})
    assert ctx is not None and ctx.trace_id == span.get_span_context().trace_id and ctx.is_remote
    link = propagation.link_from_ws_message({"meta": meta})
    assert link is not None and link.context.span_id == span.get_span_context().span_id


@pytest.mark.parametrize(
    "bad",
    [None, "", "garbage", "00-" + "0" * 32 + "-" + "1" * 16 + "-01", "00-" + "a" * 32 + "-" + "0" * 16 + "-01", "00-ZZ-1-01", 12345],
)
def test_malformed_traceparent_is_ignored(bad) -> None:
    assert propagation.parse_traceparent(bad) is None
    assert propagation.extract_ws_meta({"meta": {"traceparent": bad}}) is None
    assert propagation.extract_ws_meta({"meta": "not-a-dict"}) is None
    assert propagation.extract_ws_meta(None) is None


def test_traceparent_is_never_carried_in_query_string_contract() -> None:
    # The helpers only expose meta/header injection - there is deliberately no URL-query injector.
    assert not hasattr(propagation, "inject_query")


# ---- audit link -------------------------------------------------------------------------------


def test_trace_link_sentinel_when_no_span() -> None:
    link = current_trace_link("finagent", "1.0.0")
    assert link.is_sentinel and link.sampled is False and link.app == "finagent"
    assert link == TraceLink(app="finagent", service_version="1.0.0")
    assert SENTINEL_TRACE_LINK.is_sentinel and span_link_from(link) is None and span_link_from(None) is None


def test_trace_link_from_active_span_and_resume_link(tracing) -> None:
    with spans.hitl_gate_span("requested", "step_approval", app="finagent") as span:
        link = current_trace_link("finagent", "2.0.0")
        assert propagation.current_traceparent() == link.traceparent
    ctx = span.get_span_context()
    assert link.trace_id == f"{ctx.trace_id:032x}" and link.span_id == f"{ctx.span_id:016x}" and link.sampled
    resumed = span_link_from(link)
    assert resumed is not None and resumed.context.trace_id == ctx.trace_id
    assert TraceLink.model_validate_json(link.model_dump_json()) == link  # persistable in Cosmos


# ---- deprecated shims -------------------------------------------------------------------------


def test_compat_shims_keep_signatures_and_warn() -> None:
    import asyncio

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        svc = ObservabilityService()
        tele = get_telemetry()
    assert sum(issubclass(w.category, DeprecationWarning) for w in caught) >= 2
    svc.set_execution_metadata(**{"accel.app": "deep_research", "client.name": "ACME"})
    svc.record_event("research_started", **{"accel.workflow.name": "deep_research", "topic": "SSN 123-45-6789"})
    svc.record_error("research_failed", ValueError("x"), foo="bar")
    svc.track_metric("accel.workflow.run.duration", 1.0, **{"accel.workflow.name": "deep_research"})
    assert tele.get_tracer("finagent") is not None
    asyncio.run(svc.shutdown())  # async signature preserved
