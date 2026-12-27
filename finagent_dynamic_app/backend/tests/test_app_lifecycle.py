"""FinAgent lifespan wiring; unit doubles do not prove Azure readiness."""

from __future__ import annotations

import os
import hashlib
import hmac
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app import main
from app.routers import orchestration


@pytest.fixture
def runtime(monkeypatch):
    orchestrator = Mock(initialize=AsyncMock(), shutdown=AsyncMock())
    constructor = Mock(return_value=orchestrator)
    monkeypatch.setattr(main, "TaskOrchestrator", constructor)
    monkeypatch.setattr(main, "configure_accelerator_observability", Mock())
    monkeypatch.setattr(main, "shutdown_observability", Mock())
    monkeypatch.setattr(main, "clear_native_public_clients", Mock())
    monkeypatch.setattr(main.chat, "_chat_publisher", None)
    monkeypatch.setattr(orchestration, "_task_orchestrator", None)
    monkeypatch.setattr(main, "app", main.create_app())
    return orchestrator, constructor


def test_readiness_and_routes_share_one_lifespan_owned_orchestrator(runtime):
    orchestrator, constructor = runtime
    assert TestClient(main.app).get("/health").status_code == 503
    with TestClient(main.app) as client:
        assert client.get("/health").json()["status"] == "healthy"
        assert orchestration._task_orchestrator is orchestrator
        assert main.app.state.task_orchestrator is orchestrator
        constructor.assert_called_once()
        orchestrator.initialize.assert_awaited_once()
    orchestrator.shutdown.assert_awaited_once()
    assert TestClient(main.app).get("/health").status_code == 503
    assert orchestration._task_orchestrator is None
    main.shutdown_observability.assert_called_once()
    main.clear_native_public_clients.assert_called_once()


def test_local_backend_identity_requires_ready_loopback_and_valid_challenge(monkeypatch):
    secret = "a" * 64
    nonce = "b" * 64
    monkeypatch.setenv("FINAGENT_LOCAL_BACKEND_SECRET", secret)
    monkeypatch.setattr(main, "TaskOrchestrator", Mock(return_value=Mock(initialize=AsyncMock(), shutdown=AsyncMock())))
    monkeypatch.setattr(main, "configure_accelerator_observability", Mock())
    monkeypatch.setattr(main, "shutdown_observability", Mock())
    app = main.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1234))
    headers = {"x-finagent-backend-nonce": nonce}
    assert client.get("/_finagent/local-proof", headers=headers).status_code == 503
    with client:
        response = client.get("/_finagent/local-proof", headers=headers)
        expected = hmac.new(bytes.fromhex(secret), f"finagent-local-backend-v1:{nonce}".encode(), hashlib.sha256).hexdigest()
        assert response.status_code == 200 and response.text == expected
        assert client.get("/_finagent/local-proof", headers={"x-finagent-backend-nonce": "invalid"}).status_code == 503
        remote = TestClient(app, base_url="http://127.0.0.1:8000", client=("192.0.2.1", 1234))
        assert remote.get("/_finagent/local-proof", headers=headers).status_code == 503


def test_failed_initialization_closes_resources_without_publishing_a_runtime(runtime):
    orchestrator, _ = runtime
    orchestrator.initialize.side_effect = RuntimeError("initialization failed")
    with pytest.raises(RuntimeError, match="initialization failed"):
        with TestClient(main.app):
            pytest.fail("startup must fail")
    orchestrator.shutdown.assert_awaited_once()
    assert orchestration._task_orchestrator is None
    assert main.task_orchestrator is None
    assert TestClient(main.app).get("/health").status_code == 503
    main.shutdown_observability.assert_called_once()
    main.clear_native_public_clients.assert_called_once()


def test_telemetry_cleanup_runs_even_when_orchestrator_shutdown_fails(runtime):
    orchestrator, _ = runtime
    orchestrator.shutdown.side_effect = RuntimeError("shutdown failed")
    with pytest.raises(RuntimeError, match="shutdown failed"):
        with TestClient(main.app):
            pass
    main.shutdown_observability.assert_called_once()
    main.clear_native_public_clients.assert_called_once()
    assert orchestration._task_orchestrator is None


def test_chat_workers_stop_before_publisher_and_orchestrator(runtime, monkeypatch):
    orchestrator, _ = runtime
    order = []

    async def stop_workers():
        order.append("workers")

    async def stop_publisher():
        order.append("publisher")

    async def stop_orchestrator():
        order.append("orchestrator")

    monkeypatch.setattr(main.chat._chat_run_manager, "shutdown", stop_workers)
    orchestrator.shutdown.side_effect = stop_orchestrator
    with TestClient(main.app):
        monkeypatch.setattr(main.chat, "_chat_publisher", SimpleNamespace(shutdown=stop_publisher))
    assert order == ["workers", "publisher", "orchestrator"]


@pytest.mark.asyncio
async def test_real_orchestrator_attempts_factory_cleanup_when_cosmos_close_fails():
    from app.infra.settings import Settings
    from app.services.task_orchestrator import TaskOrchestrator

    cosmos = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("Cosmos close failed")))
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=cosmos)
    orchestrator.agent_factory = SimpleNamespace(close=AsyncMock())
    with pytest.raises(RuntimeError, match="Cosmos close failed"):
        await orchestrator.shutdown()
    orchestrator.agent_factory.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_factory_attempts_remaining_clients_and_owned_credential_after_close_failure():
    from app.infra.settings import Settings
    from app.maf.agent_factory import MAFAgentFactory

    credential = SimpleNamespace(close=Mock())
    factory = MAFAgentFactory(Settings(_env_file=None), credential=credential)
    factory._owns_credential = True
    healthy = SimpleNamespace(close=AsyncMock())
    failing = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("client close failed")))
    factory._agent_clients = {"healthy": healthy, "failing": failing, "duplicate": failing}
    with pytest.raises(RuntimeError, match="client close failed"):
        await factory.close()
    failing.close.assert_awaited_once()
    healthy.close.assert_awaited_once()
    credential.close.assert_called_once()


def test_observability_reads_dotenv_and_respects_process_precedence(tmp_path, monkeypatch):
    from app.infra.settings import load_observability_settings

    monkeypatch.chdir(tmp_path)
    for key in ("APPLICATIONINSIGHTS_CONNECTION_STRING", "OBS_EXPORT_MODE"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        "APPLICATIONINSIGHTS_CONNECTION_STRING=local-test-connection\nOBS_EXPORT_MODE=none\n",
        encoding="utf-8",
    )
    settings = load_observability_settings()
    assert settings.connection_string.get_secret_value() == "local-test-connection"
    assert settings.export_mode.value == "none"
    monkeypatch.setenv("OBS_EXPORT_MODE", "otlp")
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "process-test-connection")
    settings = load_observability_settings()
    assert settings.export_mode.value == "otlp"
    assert settings.connection_string.get_secret_value() == "process-test-connection"


@pytest.mark.parametrize("enabled", [False, True])
def test_real_telemetry_bootstrap_request_parent_and_opt_out(enabled, tmp_path):
    """Pinned MAF/OTel/ASGI integration; an in-memory exporter and runtime double use no Azure."""
    code = r'''
import asyncio
import os
import sys

for key in list(os.environ):
    if key.startswith("OTEL_EXPORTER_"):
        del os.environ[key]
for key in ("ENABLE_AGENT_TELEMETRY", "ENABLE_APPLICATION_INSIGHTS_EXPORT"):
    os.environ.pop(key, None)
os.environ.update(
    OBS_EXPORT_MODE="none", OBS_ENVIRONMENT="production", ENABLE_INSTRUMENTATION="true",
    OBSERVABILITY_ENABLED="true", ENABLE_CONSOLE_EXPORTERS="true",
)

from fastapi.testclient import TestClient
from opentelemetry import trace, metrics
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from accelerator_common.observability import InitHooks
from accelerator_common.observability.otel import reset_for_tests
from app import main
from app.infra.settings import Settings
from app.maf.agent_factory import MAFAgentFactory

enabled = sys.argv[1] == "True"
reset_for_tests()
exporter = InMemorySpanExporter()
original_configure = main.configure_accelerator_observability
def configure(**kwargs):
    return original_configure(
        **kwargs, hooks=InitHooks(build_otlp_exporters=lambda _: [exporter])
    )
main.configure_accelerator_observability = configure
class RuntimeDouble:
    def __init__(self, settings):
        self.factory = MAFAgentFactory(settings, chat_client=object())
    async def initialize(self):
        await self.factory.prepare()
    async def shutdown(self):
        await self.factory.close()
main.TaskOrchestrator = RuntimeDouble
os.environ["OBS_EXPORT_MODE"] = "otlp" if enabled else "none"
before = (trace.get_tracer_provider(), metrics.get_meter_provider())
app = main.create_app()
configured = (trace.get_tracer_provider(), metrics.get_meter_provider())

async def request(path):
    sent = []
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    async def send(message):
        sent.append(message)
    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "GET", "scheme": "http",
        "server": ("testserver", 80), "client": ("127.0.0.1", 1234),
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), (
            b"traceparent", b"00-12345678901234567890123456789012-1234567890123456-01"
        )],
    }, receive, send)
    assert sent[0]["status"] == 200

with TestClient(app):
    assert (trace.get_tracer_provider(), metrics.get_meter_provider()) == configured
    asyncio.run(request("/api"))
    asyncio.run(request("/health"))
    if enabled:
        trace.get_tracer_provider().force_flush()
    else:
        assert configured == before, "disabled telemetry installed a provider"
        assert not exporter.get_finished_spans()

if enabled:
    spans = [span for span in exporter.get_finished_spans() if span.kind is trace.SpanKind.SERVER]
    assert len(spans) == 1, [span.name for span in spans]
    assert spans[0].context.trace_id == int("12345678901234567890123456789012", 16)
    assert spans[0].parent.span_id == int("1234567890123456", 16)
print("real pinned telemetry integration passed: enabled=" + str(enabled))
'''
    env = os.environ.copy()
    backend = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (backend, env.get("PYTHONPATH", ""))))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code, str(enabled)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("enabled", [False, True])
def test_two_factory_apps_share_providers_and_trace_requests(enabled, tmp_path):
    """Pinned local SDK integration, one process, no reset between app creations."""
    code = r'''
import os
import sys
import io
for key in list(os.environ):
    if key.startswith(("OTEL_", "OBS_", "OBSERVABILITY_", "ENABLE_")):
        del os.environ[key]
enabled = sys.argv[1] == "True"
os.environ.update(
    OBS_EXPORT_MODE="otlp" if enabled else "none",
    OBS_ENVIRONMENT="production", ENABLE_INSTRUMENTATION="true",
)
from fastapi.testclient import TestClient
from opentelemetry import _logs, metrics, trace
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import accelerator_common.observability as shared

before = (trace.get_tracer_provider(), metrics.get_meter_provider(), _logs.get_logger_provider())
exporter = InMemorySpanExporter()
metric_exporter = ConsoleMetricExporter(out=io.StringIO())
log_exporter = InMemoryLogRecordExporter()
original_configure = shared.configure_accelerator_observability
def configure(**kwargs):
    return original_configure(
        **kwargs, hooks=shared.InitHooks(
            build_otlp_exporters=lambda _: [exporter, metric_exporter, log_exporter]
        )
    )
shared.configure_accelerator_observability = configure
from app import main

first = main.app
handle = first.state.observability
configured = (trace.get_tracer_provider(), metrics.get_meter_provider(), _logs.get_logger_provider())
second = main.create_app()
assert second is not first
assert second.state.observability is handle and shared.current_handle() is handle
assert (trace.get_tracer_provider(), metrics.get_meter_provider(), _logs.get_logger_provider()) == configured

for index, app in enumerate((first, second), 1):
    trace_id = f"{index:032x}"
    headers = {"traceparent": f"00-{trace_id}-1234567890123456-01"}
    client = TestClient(app)
    assert client.get("/api?taskId=RV010-PRIVATE-QUERY", headers=headers).status_code == 200
    assert client.get("/health", headers=headers).status_code == 503
    client.close()

if enabled:
    assert all(current is not original for current, original in zip(configured, before))
    assert trace.get_tracer_provider().force_flush()
    spans = [s for s in exporter.get_finished_spans() if s.kind is trace.SpanKind.SERVER]
    assert len(spans) == 2, [
        (s.name, f"{s.context.trace_id:032x}", s.instrumentation_scope.name) for s in spans
    ]
    assert {s.context.trace_id for s in spans} == {1, 2}
    assert all(s.parent.span_id == int("1234567890123456", 16) for s in spans)
    assert all("RV010-PRIVATE-QUERY" not in str(dict(s.attributes or {})) for s in spans)
else:
    assert configured == before
    assert not exporter.get_finished_spans()
'''
    env = os.environ.copy()
    backend = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (backend, env.get("PYTHONPATH", ""))))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", code, str(enabled)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
