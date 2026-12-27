"""P01-T03: sensitive-data startup guard, settings, idempotent init, fail-open exporters."""

from __future__ import annotations

import logging
import os
from typing import Any

import pytest

from accelerator_common.observability import (
    ExportMode,
    InitHooks,
    ObservabilitySettings,
    SensitiveDataGuardError,
    configure_accelerator_observability,
    configure_accelerator_observability_async,
    current_handle,
    resolve_sensitive_data,
    shutdown_observability,
)

CS = "InstrumentationKey=00000000-0000-0000-0000-000000000000;IngestionEndpoint=https://example.invalid/"


class _Calls:
    def __init__(self) -> None:
        self.azure_monitor: list[dict[str, Any]] = []
        self.providers: list[dict[str, Any]] = []
        self.enable: list[dict[str, Any]] = []
        self.fastapi: list[Any] = []
        self.httpx: list[bool] = []

    def hooks(self, **overrides: Any) -> InitHooks:
        base = dict(
            configure_azure_monitor=lambda **kw: self.azure_monitor.append(kw),
            configure_otel_providers=lambda **kw: self.providers.append(kw),
            enable_instrumentation=lambda **kw: self.enable.append(kw),
            build_credential=lambda: "ENTRA-CREDENTIAL",
            build_otlp_exporters=lambda endpoint: [],
            instrument_fastapi=lambda app: self.fastapi.append(app),
            instrument_httpx=lambda: self.httpx.append(True),
            configure_logs=False,
            get_meter=lambda: __import__("opentelemetry.metrics", fromlist=["x"]).get_meter("t"),
        )
        base.update(overrides)
        return InitHooks(**base)


# ---- settings / guard ----------------------------------------------------------------------


def test_defaults_are_production_safe() -> None:
    s = ObservabilitySettings.from_env({})
    assert s.obs_environment == "production" and s.export_mode is ExportMode.AZURE_MONITOR
    assert s.enable_sensitive_data_requested is False
    assert s.emit_pseudonymous_user_id is False and s.emit_query_hmac is False  # COND-PRIV-07/08
    assert s.enable_instrumentation is True


def test_local_defaults_to_local_export() -> None:
    assert ObservabilitySettings.from_env({"OBS_ENVIRONMENT": "local"}).export_mode is ExportMode.LOCAL


def test_correlation_ids_forced_off_in_production() -> None:
    env = {"OBS_EMIT_PSEUDONYMOUS_USER_ID": "true", "OBS_EMIT_QUERY_HMAC": "true"}
    prod = ObservabilitySettings.from_env({**env, "OBS_ENVIRONMENT": "production"})
    assert not prod.emit_pseudonymous_user_id and not prod.emit_query_hmac
    dev = ObservabilitySettings.from_env({**env, "OBS_ENVIRONMENT": "dev"})
    assert dev.emit_pseudonymous_user_id and dev.emit_query_hmac  # explicit opt-in outside production


def test_legacy_aliases_stricter_wins() -> None:
    s = ObservabilitySettings.from_env({"ENABLE_SENSITIVE_DATA": "true", "OBSERVABILITY_ENABLE_SENSITIVE_DATA": "false"})
    assert s.enable_sensitive_data_requested is False
    s = ObservabilitySettings.from_env({"ENABLE_INSTRUMENTATION": "true", "ENABLE_AGENT_TELEMETRY": "false"})
    assert s.enable_instrumentation is False
    assert ObservabilitySettings.from_env({"OBSERVABILITY_ENABLE_SENSITIVE_DATA": "true", "OBS_ENVIRONMENT": "local"}).enable_sensitive_data_requested


def test_connection_string_is_masked() -> None:
    s = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    assert "00000000" not in repr(s) and "00000000" not in str(s.model_dump())
    assert s.connection_string.get_secret_value() == CS


def test_guard_allows_only_local_with_local_export() -> None:
    ok = ObservabilitySettings.from_env({"ENABLE_SENSITIVE_DATA": "true", "OBS_ENVIRONMENT": "local", "OBS_EXPORT_MODE": "local"})
    assert resolve_sensitive_data(ok) is True
    assert resolve_sensitive_data(ObservabilitySettings.from_env({})) is False


@pytest.mark.parametrize("env", ["production", "staging", "dev", "test"])
def test_guard_refuses_startup_with_remote_exporter_outside_local(env: str) -> None:
    s = ObservabilitySettings.from_env({"ENABLE_SENSITIVE_DATA": "true", "OBS_ENVIRONMENT": env})  # default azure_monitor
    with pytest.raises(SensitiveDataGuardError):
        resolve_sensitive_data(s)
    with pytest.raises(SensitiveDataGuardError):
        configure_accelerator_observability(app="finagent", service_name="svc", settings=s, hooks=_Calls().hooks())
    assert current_handle() is None


def test_guard_refuses_local_env_with_remote_exporter() -> None:
    s = ObservabilitySettings.from_env({"ENABLE_SENSITIVE_DATA": "true", "OBS_ENVIRONMENT": "local", "OBS_EXPORT_MODE": "azure_monitor"})
    with pytest.raises(SensitiveDataGuardError):
        resolve_sensitive_data(s)


def test_guard_forces_off_for_non_local_without_remote_export(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    s = ObservabilitySettings.from_env({"ENABLE_SENSITIVE_DATA": "true", "OBS_ENVIRONMENT": "test", "OBS_EXPORT_MODE": "none"})
    assert resolve_sensitive_data(s) is False
    assert any("forced_off" in r.getMessage() for r in caplog.records)


def test_init_forces_env_false_so_maf_cannot_flip_it() -> None:
    s = ObservabilitySettings.from_env({"OBS_ENVIRONMENT": "test", "OBS_EXPORT_MODE": "none"})
    os.environ["ENABLE_SENSITIVE_DATA"] = "true"  # a stray value the guard must neutralise
    handle = configure_accelerator_observability(app="finagent", service_name="svc", settings=s, hooks=_Calls().hooks())
    assert handle.sensitive_data is False
    assert os.environ["ENABLE_SENSITIVE_DATA"] == "false"
    assert os.environ["AZURE_TRACING_GEN_AI_CONTENT_RECORDING_ENABLED"] == "false"
    assert os.environ["OTEL_PROPAGATORS"] == "tracecontext"


# ---- init: azure monitor vs local ------------------------------------------------------------


def test_azure_monitor_path_uses_verified_kwargs() -> None:
    calls = _Calls()
    s = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    handle = configure_accelerator_observability(
        app="finagent", service_name="finagent-backend", service_version="1.2.3", fastapi_app=object(), settings=s, hooks=calls.hooks()
    )
    assert handle.mode is ExportMode.AZURE_MONITOR and handle.connection_string_source == "env"
    kw = calls.azure_monitor[0]
    assert kw["connection_string"] == CS and kw["credential"] == "ENTRA-CREDENTIAL"
    assert len(kw["span_processors"]) == 1 and type(kw["span_processors"][0]).__name__ == "RedactingSpanProcessor"
    assert kw["views"] and kw["resource"].attributes["service.name"] == "finagent-backend"
    assert kw["resource"].attributes["service.namespace"] == "accelerator"
    assert kw["resource"].attributes["deployment.environment"] == "production"
    assert calls.enable == [{"enable_sensitive_data": False}]
    assert calls.providers == []  # one export path: MAF never owns providers in this mode
    assert {"maf", "fastapi", "httpx"} <= set(handle.instrumented)


def test_local_path_supplies_wrapped_console_exporters_without_native_auto_export() -> None:
    calls = _Calls()
    s = ObservabilitySettings.from_env({"OBS_ENVIRONMENT": "local", "ENABLE_SENSITIVE_DATA": "true"})
    handle = configure_accelerator_observability(app="deep_research", service_name="dr", settings=s, hooks=calls.hooks())
    assert handle.mode is ExportMode.LOCAL and handle.sensitive_data is True
    kw = calls.providers[0]
    assert kw["enable_sensitive_data"] is True and kw["service_name"] == "dr"
    assert kw["views"] and kw["enable_console_exporters"] is False
    assert [type(exporter).__name__ for exporter in kw["exporters"]] == [
        "RedactingSpanExporter", "ConsoleMetricExporter", "ConsoleLogRecordExporter",
    ]
    assert type(kw["exporters"][0]._inner).__name__ == "ConsoleSpanExporter"
    assert calls.azure_monitor == []
    assert calls.enable == [{"enable_sensitive_data": True}]


def test_span_exporters_we_build_are_wrapped_in_redaction() -> None:
    class FakeSpanExporter:
        def export(self, spans): return spans
        def shutdown(self): pass

    class FakeMetricExporter:
        def export(self, x): return x

    FakeSpanExporter.__name__ = "OTLPSpanExporter"
    calls = _Calls()
    hooks = calls.hooks(build_otlp_exporters=lambda endpoint: [FakeSpanExporter(), FakeMetricExporter()])
    s = ObservabilitySettings.from_env({"OBS_ENVIRONMENT": "local"})
    configure_accelerator_observability(app="advisor", service_name="a", settings=s, hooks=hooks)
    exporters = calls.providers[0]["exporters"]
    assert type(exporters[0]).__name__ == "RedactingSpanExporter"
    assert type(exporters[1]).__name__ == "FakeMetricExporter"


def test_custom_sdk_span_exporter_is_wrapped_regardless_of_class_name() -> None:
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    class CustomSink(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def shutdown(self):
            pass

    calls = _Calls()
    hooks = calls.hooks(build_otlp_exporters=lambda endpoint: [CustomSink()])
    settings = ObservabilitySettings.from_env({"OBS_EXPORT_MODE": "otlp"})
    configure_accelerator_observability(app="finagent", service_name="svc", settings=settings, hooks=hooks)
    assert type(calls.providers[0]["exporters"][0]).__name__ == "RedactingSpanExporter"


def test_init_is_idempotent() -> None:
    calls = _Calls()
    s = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    first = configure_accelerator_observability(app="finagent", service_name="a", settings=s, hooks=calls.hooks())
    second = configure_accelerator_observability(app="advisor", service_name="b", settings=s, hooks=calls.hooks())
    assert first is second and current_handle() is first
    assert len(calls.azure_monitor) == 1 and len(calls.enable) == 1
    shutdown_observability(timeout_s=0.5)
    assert current_handle() is None


def test_shutdown_is_bounded_and_attempts_all_provider_closes(monkeypatch) -> None:
    import threading
    import time
    from opentelemetry import _logs, metrics, trace

    release = threading.Event()
    closed = []

    class Provider:
        def __init__(self, name, block=False):
            self.name = name
            self.block = block

        def force_flush(self, _timeout):
            if self.block:
                release.wait(5)

        def shutdown(self):
            closed.append(self.name)

    monkeypatch.setattr(trace, "get_tracer_provider", lambda: Provider("trace", block=True))
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: Provider("metrics"))
    monkeypatch.setattr(_logs, "get_logger_provider", lambda: Provider("logs"))
    started = time.monotonic()
    try:
        shutdown_observability(timeout_s=0.2)
        assert time.monotonic() - started < 1
        assert set(closed) == {"trace", "metrics", "logs"}
    finally:
        release.set()


def test_each_app_is_instrumented_once_without_reinitializing_providers() -> None:
    class App:
        pass

    calls = _Calls()
    settings = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    first_app, second_app = App(), App()
    first = configure_accelerator_observability(
        app="finagent", service_name="a", fastapi_app=first_app, settings=settings, hooks=calls.hooks()
    )
    second = configure_accelerator_observability(
        app="finagent", service_name="a", fastapi_app=second_app, settings=settings, hooks=calls.hooks()
    )
    repeated = configure_accelerator_observability(
        app="finagent", service_name="a", fastapi_app=second_app, settings=settings, hooks=calls.hooks()
    )
    assert first is second is repeated
    assert calls.fastapi == [first_app, second_app]
    assert len(calls.azure_monitor) == len(calls.enable) == len(calls.httpx) == 1


def test_none_mode_does_not_instrument_later_apps() -> None:
    calls = _Calls()
    settings = ObservabilitySettings.from_env({"OBS_EXPORT_MODE": "none"})
    first = configure_accelerator_observability(
        app="finagent", service_name="a", fastapi_app=object(), settings=settings, hooks=calls.hooks()
    )
    second = configure_accelerator_observability(
        app="finagent", service_name="a", fastapi_app=object(), settings=settings, hooks=calls.hooks()
    )
    assert first is second and first.mode is ExportMode.NONE
    assert calls.fastapi == [] and calls.httpx == [] and calls.providers == []


@pytest.mark.parametrize("mode", ["local", "otlp"])
def test_missing_otlp_dependency_is_reported_as_degraded(mode: str) -> None:
    def missing(endpoint):
        raise ImportError("optional OTLP exporter unavailable")

    calls = _Calls()
    settings = ObservabilitySettings.from_env({"OBS_ENVIRONMENT": "local", "OBS_EXPORT_MODE": mode})
    handle = configure_accelerator_observability(
        app="finagent", service_name="svc", settings=settings,
        hooks=calls.hooks(build_otlp_exporters=missing),
    )
    assert handle.degraded
    if mode == "local":
        assert handle.mode is ExportMode.LOCAL
        assert type(calls.providers[0]["exporters"][0]).__name__ == "RedactingSpanExporter"
    else:
        assert handle.mode is ExportMode.NONE and calls.providers == []


def test_fail_open_when_exporter_setup_raises(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)

    def boom(**kwargs: Any) -> None:
        raise RuntimeError("ingestion endpoint unreachable")

    s = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    handle = configure_accelerator_observability(app="finagent", service_name="a", settings=s, hooks=_Calls().hooks(configure_azure_monitor=boom))
    assert handle.mode is ExportMode.NONE and handle.degraded  # app keeps running
    assert any("telemetry.export.failed" in r.getMessage() for r in caplog.records)
    assert CS not in caplog.text  # connection string never logged


def test_maf_failure_reports_existing_providers_as_degraded(caplog: pytest.LogCaptureFixture) -> None:
    def fail_enable(**kwargs: Any) -> None:
        raise RuntimeError("synthetic enable failure")

    calls = _Calls()
    settings = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    handle = configure_accelerator_observability(
        app="finagent", service_name="svc", settings=settings,
        hooks=calls.hooks(enable_instrumentation=fail_enable),
    )
    assert handle.mode is ExportMode.AZURE_MONITOR and handle.degraded
    assert len(calls.azure_monitor) == 1 and "maf" not in handle.instrumented
    assert "telemetry.instrumentation.failed target=maf" in caplog.text


def test_failed_otlp_provider_setup_closes_constructed_exporters() -> None:
    class FakeSpanExporter:
        def __init__(self) -> None:
            self.closed = 0

        def export(self, spans):
            return spans

        def shutdown(self):
            self.closed += 1

    def fail_setup(**kwargs: Any) -> None:
        raise RuntimeError("synthetic setup failure")

    exporter = FakeSpanExporter()
    settings = ObservabilitySettings.from_env({"OBS_EXPORT_MODE": "otlp"})
    hooks = _Calls().hooks(
        build_otlp_exporters=lambda endpoint: [exporter], configure_otel_providers=fail_setup
    )
    handle = configure_accelerator_observability(
        app="finagent", service_name="svc", settings=settings, hooks=hooks
    )
    assert handle.mode is ExportMode.NONE and handle.degraded and exporter.closed == 1


def test_fail_open_when_credential_build_raises() -> None:
    def bad_cred() -> Any:
        raise RuntimeError("no managed identity")

    s = ObservabilitySettings.from_env({"APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    handle = configure_accelerator_observability(app="finagent", service_name="a", settings=s, hooks=_Calls().hooks(build_credential=bad_cred))
    assert handle.mode is ExportMode.NONE and handle.degraded


def test_missing_connection_string_degrades_not_crashes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    handle = configure_accelerator_observability(app="finagent", service_name="a", settings=ObservabilitySettings.from_env({}), hooks=_Calls().hooks())
    assert handle.mode is ExportMode.NONE and handle.connection_string_source == "none" and handle.degraded


def test_connection_string_from_foundry_project_sync() -> None:
    class _Telemetry:
        def get_application_insights_connection_string(self) -> str:
            return CS

    calls = _Calls()
    project = type("P", (), {"telemetry": _Telemetry()})()
    handle = configure_accelerator_observability(
        app="finagent", service_name="a", project_client=project, settings=ObservabilitySettings.from_env({}), hooks=calls.hooks()
    )
    assert handle.connection_string_source == "foundry_project" and calls.azure_monitor[0]["connection_string"] == CS


def test_connection_string_from_foundry_project_async() -> None:
    import asyncio

    class _Telemetry:
        async def get_application_insights_connection_string(self) -> str:
            return CS

    calls = _Calls()
    project = type("P", (), {"telemetry": _Telemetry()})()

    async def run():
        return await configure_accelerator_observability_async(
            app="finagent", service_name="a", project_client=project, settings=ObservabilitySettings.from_env({}), hooks=calls.hooks()
        )

    handle = asyncio.run(run())
    assert handle.connection_string_source == "foundry_project" and calls.azure_monitor[0]["connection_string"] == CS


def test_instrumentation_disabled_means_none() -> None:
    s = ObservabilitySettings.from_env({"ENABLE_INSTRUMENTATION": "false", "APPLICATIONINSIGHTS_CONNECTION_STRING": CS})
    calls = _Calls()
    handle = configure_accelerator_observability(app="finagent", service_name="a", settings=s, hooks=calls.hooks())
    assert handle.mode is ExportMode.NONE and calls.azure_monitor == [] and calls.providers == []
