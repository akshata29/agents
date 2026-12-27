"""P01-T03 / G1: redaction canary - zero occurrences of synthetic secrets in spans, metrics, logs.

Canaries are synthetic. They are pushed through the *real* SDK pipeline (TracerProvider ->
RedactingSpanProcessor -> in-memory exporter; MeterProvider + in-memory reader; stdlib logging with the
redacting filter; structlog processor) and the serialized output is searched for every canary.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode

from accelerator_common.observability import (
    MetricsRegistry,
    RedactingLogFilter,
    RedactingSpanProcessor,
    RedactionPolicy,
    build_views,
    redact_attributes,
    scrub_text,
)
from accelerator_common.observability.logging import make_redact_processor
from accelerator_common.observability.redaction import (
    RedactingSpanExporter,
    pseudonymize_user_id,
    query_hmac,
    scrub_url,
)

SSN = "123-45-6789"
JWT = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ.c2lnbmF0dXJlLXZhbHVl"  # secret-scan:allow synthetic canary
SAS_SIG = "Zm9vYmFyU0FTc2lnbmF0dXJlMTIzNA%3D%3D"
SAS_URL = f"https://store.blob.core.windows.net/docs/q3.pdf?sv=2024-11-04&se=2027-01-01&sig={SAS_SIG}"
TRANSCRIPT = "the client said he is retiring next March and wants to move his whole IRA into one stock"
QSA = "Bearer-style-delegated-token-ABCDEF123456"
FILENAME = "Acme_Confidential_Merger_Model_v7.xlsx"
CQL = "SELECT * FROM c WHERE c.userId = 'oid-9f8e7d6c'"
EMAIL = "pat.canary@example.invalid"
CARD = "4111 1111 1111 1111"  # Luhn-valid test PAN

ALL_CANARIES = [SSN, JWT, SAS_SIG, TRANSCRIPT, QSA, FILENAME, CQL, EMAIL, "4111 1111 1111 1111", "sv=2024-11-04"]


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str, sort_keys=True)


def _pipeline(policy: RedactionPolicy | None = None):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(RedactingSpanProcessor(policy or RedactionPolicy()))  # redaction FIRST
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _serialize(spans) -> str:
    out = []
    for s in spans:
        out.append(
            {
                "name": s.name,
                "attributes": dict(s.attributes or {}),
                "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in s.events],
                "status": [str(s.status.status_code), s.status.description],
            }
        )
    return _dump(out)


def test_span_canary_all_layers() -> None:
    provider, exporter = _pipeline()
    tracer = provider.get_tracer("canary")
    with tracer.start_as_current_span(f"GET /clients/{SSN}") as span:
        # registered/standard keys carrying secrets in their VALUES (layer 2 value scrubbing)
        span.set_attribute("exception.message", f"failed for {SSN} token {JWT} at {SAS_URL}")
        span.set_attribute("url.full", SAS_URL + "&code=abc123")
        span.set_attribute("http.url", f"https://api.example.invalid/search?query={TRANSCRIPT}")
        span.set_attribute("exception.stacktrace", f"File upload {FILENAME} failed for {EMAIL}; card {CARD}")
        # denylisted keys (content / headers / identifiers)
        span.set_attribute("advisor.transcript.text", TRANSCRIPT)
        span.set_attribute("advisor.transcript.partial", TRANSCRIPT)
        span.set_attribute("http.request.header.x-ms-query-source-authorization", QSA)
        span.set_attribute("x-ms-query-source-authorization", QSA)
        span.set_attribute("http.request.header.x-ms-client-principal", "eyJwcmluY2lwYWwiOiJ4In0=")
        span.set_attribute("db.query.text", CQL)
        span.set_attribute("db.statement", CQL)
        span.set_attribute("file.name", FILENAME)
        span.set_attribute("upload.filename", FILENAME)
        span.set_attribute("gen_ai.input.messages", TRANSCRIPT)
        span.set_attribute("gen_ai.output.messages", TRANSCRIPT)
        span.set_attribute("gen_ai.tool.call.arguments", f'{{"client":"{SSN}"}}')
        span.set_attribute("user.email", EMAIL)
        # unregistered key (strict allow-list)
        span.set_attribute("custom.free_text", TRANSCRIPT)
        span.add_event("speech.final", {"speech.text": TRANSCRIPT, "note": SSN, "http.url": SAS_URL})
        span.set_status(Status(StatusCode.ERROR, f"upstream said {JWT} for {SSN}"))
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    dump = _serialize(spans)
    for canary in ALL_CANARIES:
        assert canary not in dump, f"canary leaked into span output: {canary!r}"
    # sanity: the processor did not simply wipe everything
    assert "exception.message" in dump and "REDACTED" in dump


def test_url_query_string_is_stripped_but_route_kept() -> None:
    assert scrub_url(SAS_URL) == "https://store.blob.core.windows.net/docs/q3.pdf"
    assert scrub_url("https://user:pw@host.example.invalid/a/b?x=1#frag") == "https://host.example.invalid/a/b"
    provider, exporter = _pipeline()
    with provider.get_tracer("t").start_as_current_span("http") as span:
        span.set_attribute("url.full", "https://api.example.invalid/v1/items?access_token=abc&q=secret")
    attrs = dict(exporter.get_finished_spans()[0].attributes)
    assert attrs["url.full"] == "https://api.example.invalid/v1/items"


def test_uploaded_filenames_are_scrubbed_from_values() -> None:
    text = scrub_text(f"processing {FILENAME} and C:\\Users\\pat\\Documents\\{FILENAME} and /mnt/uploads/{FILENAME}")
    assert FILENAME not in text and "Acme_Confidential" not in text


def test_allow_listed_standard_attributes_survive() -> None:
    provider, exporter = _pipeline()
    with provider.get_tracer("t").start_as_current_span("ok") as span:
        for k, v in {
            "http.request.method": "POST", "http.response.status_code": 200, "http.route": "/api/plan",
            "gen_ai.operation.name": "invoke_agent", "gen_ai.token.type": "input", "gen_ai.usage.input_tokens": 12,
            "accel.app": "finagent", "accel.run_kind": "evaluation", "error.type": "TimeoutError", "db.system": "cosmosdb",
        }.items():
            span.set_attribute(k, v)
    attrs = dict(exporter.get_finished_spans()[0].attributes)
    assert attrs["gen_ai.token.type"] == "input" and attrs["gen_ai.usage.input_tokens"] == 12
    assert attrs["accel.run_kind"] == "evaluation" and attrs["http.route"] == "/api/plan"


def test_sensitive_data_policy_allows_content_only_when_effective_true() -> None:
    provider, exporter = _pipeline(RedactionPolicy(sensitive_data=True))
    with provider.get_tracer("t").start_as_current_span("local") as span:
        span.set_attribute("gen_ai.input.messages", "synthetic prompt text")
        span.set_attribute("http.request.header.authorization", "Bearer abcdefghijklmnop")  # still denied
    attrs = dict(exporter.get_finished_spans()[0].attributes)
    assert attrs["gen_ai.input.messages"] == "synthetic prompt text"
    assert "http.request.header.authorization" not in attrs


def test_user_id_and_query_hmac_default_off_and_hash_only_when_enabled() -> None:
    key = b"k" * 32
    uid, qh = pseudonymize_user_id("oid-1", key), query_hmac("client name", key)
    assert len(uid) == 16 and len(qh) == 12
    raw = {"user.id": "oid-1-raw", "accel.iq.query.hmac": qh}
    clean, _ = redact_attributes(raw, RedactionPolicy())
    assert "user.id" not in clean and "accel.iq.query.hmac" not in clean  # COND-PRIV-07 / 08 defaults
    clean, _ = redact_attributes({"user.id": uid, "accel.iq.query.hmac": qh}, RedactionPolicy(emit_pseudonymous_user_id=True, emit_query_hmac=True))
    assert clean["user.id"] == uid and clean["accel.iq.query.hmac"] == qh
    clean, _ = redact_attributes({"user.id": "oid-1-raw"}, RedactionPolicy(emit_pseudonymous_user_id=True))
    assert "user.id" not in clean  # raw (non-HMAC) identifiers are never emitted


def test_processor_fails_closed_on_error() -> None:
    class _Boom(RedactingSpanProcessor):
        def _redact(self, span: Any) -> None:
            raise RuntimeError("rule exploded")

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(_Boom())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("t").start_as_current_span("x") as span:
        span.set_attribute("exception.message", SSN)
        span.add_event("e", {"exception.message": SSN})
    dump = _serialize(exporter.get_finished_spans())
    assert SSN not in dump


def test_exporter_wrapper_redacts_for_exporters_we_construct() -> None:
    inner = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(inner)))
    with provider.get_tracer("t").start_as_current_span("x") as span:
        span.set_attribute("exception.message", f"{SSN} {JWT}")
    dump = _serialize(inner.get_finished_spans())
    assert SSN not in dump and JWT not in dump


def test_metrics_never_carry_canaries_or_unregistered_dimensions() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=build_views())
    registry = MetricsRegistry(provider.get_meter("t"), app="finagent")
    registry.record(
        "M4", 1,
        {
            "gen_ai.tool.name": "get_quote", "accel.tool.outcome": "ok", "accel.tool.approval_mode": "never_require",
            "user.id": SSN, "client.name": TRANSCRIPT, "query": QSA, "file.name": FILENAME,
        },
    )
    registry.record("M3", 1.5, {"accel.workflow.name": f"wf-{SSN}", "accel.workflow.outcome": TRANSCRIPT})
    data = reader.get_metrics_data()
    dump = _dump(data.to_json() if hasattr(data, "to_json") else str(data))
    for canary in (SSN, TRANSCRIPT, QSA, FILENAME):
        assert canary not in dump
    assert "dropped_attributes" in dump  # M12 counted the drops
    assert '"other"' in dump or "other" in dump  # unknown enums coerced to 'other'


def test_logs_stdlib_filter_and_structlog_processor(log_capture) -> None:
    logger = logging.getLogger("canary.logs")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    log_capture.addFilter(RedactingLogFilter())
    logger.addHandler(log_capture)
    try:
        logger.info("user %s sent %s", SSN, JWT, extra={"transcript": TRANSCRIPT, "note": f"see {SAS_URL}", "x-ms-query-source-authorization": QSA})
        try:
            raise RuntimeError(f"bad token {JWT} for {EMAIL} reading {FILENAME}")
        except RuntimeError:
            logger.error("operation failed", exc_info=True)
    finally:
        logger.removeHandler(log_capture)
    text = "\n".join(log_capture.lines)
    for canary in (SSN, JWT, SAS_SIG, TRANSCRIPT, QSA, EMAIL, FILENAME):
        assert canary not in text, f"canary leaked into logs: {canary!r}"

    processor = make_redact_processor()
    event = processor(None, "info", {"event": f"hello {SSN}", "transcript": TRANSCRIPT, "api_key": "abc", "ok": "fine"})
    assert SSN not in _dump(event) and "transcript" not in event and "api_key" not in event and event["ok"] == "fine"


def test_local_console_exporter_redacts_real_asgi_query(tmp_path: Path) -> None:
    """Local SDK integration: real console exporter and ASGI instrumentation, no Azure."""
    code = r'''
import os
for key in list(os.environ):
    if key.startswith(("OTEL_", "OBS_", "OBSERVABILITY_", "ENABLE_")):
        del os.environ[key]
os.environ.update(
    OBS_ENVIRONMENT="local", OBS_EXPORT_MODE="local",
    ENABLE_INSTRUMENTATION="true", ENABLE_SENSITIVE_DATA="false",
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from accelerator_common.observability import InitHooks, configure_accelerator_observability

app = FastAPI()
@app.get("/probe")
def probe():
    trace.get_current_span().set_attribute("gen_ai.input.messages", "RV008-PRIVATE-CONTENT")
    return {"ok": True}

handle = configure_accelerator_observability(
    app="finagent", service_name="console-canary", fastapi_app=app,
    hooks=InitHooks(build_otlp_exporters=lambda _: []),
)
assert handle.mode.value == "local" and handle.sensitive_data is False
response = TestClient(app).get("/probe?taskId=RV008-PRIVATE-QUERY")
assert response.status_code == 200
assert trace.get_tracer_provider().force_flush()
'''
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RV008-PRIVATE-QUERY" not in result.stdout
    assert "RV008-PRIVATE-CONTENT" not in result.stdout
    decoder = json.JSONDecoder()
    output = result.stdout.strip()
    objects = []
    while output:
        value, end = decoder.raw_decode(output)
        objects.append(value)
        output = output[end:].lstrip()
    server_spans = [obj for obj in objects if obj.get("kind") == "SpanKind.SERVER"]
    assert len(server_spans) == 1
    assert server_spans[0]["name"] == "GET /probe"


@pytest.mark.parametrize(
    ("protocol", "profile", "endpoint_source"),
    [
        ("grpc", "production", "base"),
        ("http/protobuf", "production", "base"),
        ("grpc", "local", "base"),
        ("http/protobuf", "local", "base"),
        ("grpc", "production", "traces"),
        ("http/protobuf", "production", "traces"),
        ("grpc", "production", "extension"),
        ("grpc", "production", "extension_distinct"),
    ],
)
def test_environment_otlp_exports_redacted_asgi_span_once(
    protocol: str, profile: str, endpoint_source: str, tmp_path: Path
) -> None:
    """Local SDK integration: real OTLP exporters to a disposable loopback collector."""
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    pytest.importorskip("opentelemetry.proto.collector.trace.v1.trace_service_pb2")
    from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
    from opentelemetry.proto.trace.v1.trace_pb2 import Span

    received = []
    received_headers = []
    extension_received = []
    if protocol == "grpc":
        grpc = pytest.importorskip("grpc")
        pytest.importorskip("opentelemetry.exporter.otlp.proto.grpc.trace_exporter")
        from opentelemetry.proto.collector.logs.v1 import logs_service_pb2, logs_service_pb2_grpc
        from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2, metrics_service_pb2_grpc
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2_grpc

        class TraceCollector(trace_service_pb2_grpc.TraceServiceServicer):
            def __init__(self, target):
                self.target = target

            def Export(self, request, context):
                self.target.append(request.SerializeToString())
                if self.target is received:
                    received_headers.append(dict(context.invocation_metadata()))
                return trace_service_pb2.ExportTraceServiceResponse()

        class MetricCollector(metrics_service_pb2_grpc.MetricsServiceServicer):
            def Export(self, request, context):
                return metrics_service_pb2.ExportMetricsServiceResponse()

        class LogCollector(logs_service_pb2_grpc.LogsServiceServicer):
            def Export(self, request, context):
                return logs_service_pb2.ExportLogsServiceResponse()

        executor = ThreadPoolExecutor(max_workers=4)
        server = grpc.server(executor)
        trace_service_pb2_grpc.add_TraceServiceServicer_to_server(TraceCollector(received), server)
        metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(MetricCollector(), server)
        logs_service_pb2_grpc.add_LogsServiceServicer_to_server(LogCollector(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        extension_server = None
        extension_port = port
        if endpoint_source == "extension_distinct":
            extension_server = grpc.server(executor)
            trace_service_pb2_grpc.add_TraceServiceServicer_to_server(
                TraceCollector(extension_received), extension_server
            )
            metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(MetricCollector(), extension_server)
            logs_service_pb2_grpc.add_LogsServiceServicer_to_server(LogCollector(), extension_server)
            extension_port = extension_server.add_insecure_port("127.0.0.1:0")
            extension_server.start()

        def stop_server():
            server.stop(0).wait(timeout=10)
            if extension_server is not None:
                extension_server.stop(0).wait(timeout=10)
            executor.shutdown(wait=True)
    else:
        pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/v1/traces":
                    received.append(body)
                    received_headers.append({key.lower(): value for key, value in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        extension_port = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop_server():
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)

    code = r'''
import os
import sys
for key in list(os.environ):
    if key.startswith(("OTEL_", "OBS_", "OBSERVABILITY_", "ENABLE_")) or key == "VS_CODE_EXTENSION_PORT":
        del os.environ[key]
profile, endpoint_source, extension_port = sys.argv[3:]
os.environ.update(
    OBS_ENVIRONMENT=profile, OBS_EXPORT_MODE="local" if profile == "local" else "otlp",
    ENABLE_INSTRUMENTATION="true", ENABLE_SENSITIVE_DATA="false",
    OTEL_EXPORTER_OTLP_PROTOCOL=sys.argv[2], OTEL_EXPORTER_OTLP_TIMEOUT="3",
    OTEL_METRIC_EXPORT_INTERVAL="60000",
    OTEL_EXPORTER_OTLP_HEADERS="x-rv008-base=base-value,x-rv008-shared=base-value",
    OTEL_EXPORTER_OTLP_TRACES_HEADERS="x-rv008-signal=trace-value,x-rv008-shared=trace-value",
)
if endpoint_source == "traces":
    os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = (
        sys.argv[1] + "/v1/traces" if sys.argv[2] == "http/protobuf" else sys.argv[1]
    )
else:
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = sys.argv[1]
if endpoint_source.startswith("extension"):
    os.environ["VS_CODE_EXTENSION_PORT"] = extension_port
exporter_environment = {key: value for key, value in os.environ.items() if key.startswith("OTEL_EXPORTER_")}
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from accelerator_common.observability import configure_accelerator_observability

app = FastAPI()
@app.get("/probe")
def probe():
    trace.get_current_span().set_attribute("gen_ai.input.messages", "RV008-PRIVATE-CONTENT")
    return {"ok": True}

handle = configure_accelerator_observability(app="finagent", service_name="otlp-canary", fastapi_app=app)
assert {key: value for key, value in os.environ.items() if key.startswith("OTEL_EXPORTER_")} == exporter_environment
assert handle.mode.value == ("local" if profile == "local" else "otlp")
assert handle.sensitive_data is False and not handle.degraded
assert TestClient(app).get("/probe?sessionId=RV008-PRIVATE-QUERY").status_code == 200
assert trace.get_tracer_provider().force_flush(timeout_millis=10000)
'''
    try:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        result = subprocess.run(
            [
                sys.executable, "-c", code, f"http://127.0.0.1:{port}", protocol, profile,
                endpoint_source, str(extension_port),
            ],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "RV008-PRIVATE-QUERY" not in result.stdout
        assert "RV008-PRIVATE-CONTENT" not in result.stdout
        if profile == "local":
            assert result.stdout.count('"kind": "SpanKind.SERVER"') == 1
    finally:
        stop_server()

    requests = [trace_service_pb2.ExportTraceServiceRequest.FromString(body) for body in received]
    serialized = "\n".join(str(request) for request in requests)
    spans = [
        span
        for request in requests
        for resource in request.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
        if span.kind == Span.SPAN_KIND_SERVER
    ]
    assert len(spans) == 1, (
        f"server spans={len(spans)}; query leaked={'RV008-PRIVATE-QUERY' in serialized}; "
        f"content leaked={'RV008-PRIVATE-CONTENT' in serialized}"
    )
    assert "RV008-PRIVATE-QUERY" not in serialized
    assert "RV008-PRIVATE-CONTENT" not in serialized
    assert spans[0].name == "GET /probe"
    assert received_headers
    assert all(headers.get("x-rv008-base") == "base-value" for headers in received_headers)
    assert all(headers.get("x-rv008-signal") == "trace-value" for headers in received_headers)
    assert all(headers.get("x-rv008-shared") == "trace-value" for headers in received_headers)
    if endpoint_source == "extension_distinct":
        extra_requests = [trace_service_pb2.ExportTraceServiceRequest.FromString(body) for body in extension_received]
        extra_serialized = "\n".join(str(request) for request in extra_requests)
        extra_spans = [
            span
            for request in extra_requests
            for resource in request.resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
            if span.kind == Span.SPAN_KIND_SERVER
        ]
        assert len(extra_spans) == 1 and extra_spans[0].name == "GET /probe"
        assert "RV008-PRIVATE-QUERY" not in extra_serialized
        assert "RV008-PRIVATE-CONTENT" not in extra_serialized
