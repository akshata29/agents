"""One idempotent observability initializer per process (observability plan sections 1.3-1.4).

* ``AZURE_MONITOR`` (production default): the Azure Monitor OpenTelemetry distro owns the
  providers -> ``configure_azure_monitor(connection_string=..., credential=<Entra>, resource=...,
  views=[...], span_processors=[RedactingSpanProcessor])``; MAF only attaches instrumentation via
  ``enable_instrumentation(enable_sensitive_data=<effective>)``.
* ``LOCAL`` / ``OTLP``: explicit OpenTelemetry SDK providers own the configured exporters;
  MAF attaches instrumentation without creating another set of exporters. Every span
  exporter is wrapped, and a redacting processor runs before export.
* ``NONE``: nothing is exported (tests / explicit opt-out).

Failure policy: **telemetry fails open** (setup failures are logged and the app starts degraded;
an already configured provider remains accurately reported). The **sensitive-data guard fails
closed** (:class:`SensitiveDataGuardError`, the process must not start).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import socket
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional, Sequence
from urllib.parse import unquote, urlsplit

from accelerator_common.observability.attributes import AccelAttr, coerce_enum
from accelerator_common.observability.logging import configure_logging
from accelerator_common.observability.metrics import MetricsRegistry, build_views
from accelerator_common.observability.propagation import configure_propagators
from accelerator_common.observability.redaction import (
    RedactingLogFilter,
    RedactingSpanExporter,
    RedactingSpanProcessor,
    RedactionPolicy,
)
from accelerator_common.observability.settings import (
    ExportMode,
    ObservabilitySettings,
    SensitiveDataGuardError,
    resolve_sensitive_data,
)

logger = logging.getLogger("accelerator_common.observability")

ConnectionSource = Literal["env", "foundry_project", "none"]
_LOCK = threading.RLock()
_HANDLE: Optional["ObservabilityHandle"] = None
_CACHED_FOUNDRY_CS: Optional[str] = None
_INSTRUMENTED_APPS: weakref.WeakSet[Any] = weakref.WeakSet()


@dataclass(frozen=True)
class ObservabilityHandle:
    mode: ExportMode
    sensitive_data: bool
    connection_string_source: ConnectionSource
    instrumented: frozenset[str]
    app: str = "unknown"
    degraded: bool = False
    metrics: Optional[MetricsRegistry] = field(default=None, repr=False, compare=False)


@dataclass
class InitHooks:
    """Injection points so tests never touch real providers. ``None`` means the real function."""

    configure_azure_monitor: Optional[Callable[..., Any]] = None
    configure_otel_providers: Optional[Callable[..., Any]] = None
    enable_instrumentation: Optional[Callable[..., Any]] = None
    build_credential: Optional[Callable[[], Any]] = None
    build_otlp_exporters: Optional[Callable[[Optional[str]], Sequence[Any]]] = None
    instrument_fastapi: Optional[Callable[[Any], None]] = None
    instrument_httpx: Optional[Callable[[], None]] = None
    configure_logs: bool = True
    get_meter: Optional[Callable[[], Any]] = None


# ----------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------


def _resource_attributes(settings: ObservabilitySettings, service_name: str, service_version: str) -> dict[str, str]:
    return {
        "service.name": service_name,
        "service.version": service_version,
        "service.namespace": "accelerator",
        "service.instance.id": os.environ.get("CONTAINER_APP_REPLICA_NAME") or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}",
        "deployment.environment": settings.obs_environment,
    }


def _build_resource(attrs: dict[str, str]) -> Any:
    from opentelemetry.sdk.resources import Resource

    return Resource.create(attrs)


def _shutdown_exporters(exporters: Sequence[Any]) -> None:
    for exporter in exporters:
        shutdown = getattr(exporter, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception as exc:
                logger.warning("telemetry.export.failed exporter=shutdown error=%s", type(exc).__name__)


def _default_otlp_exporters(endpoint: Optional[str]) -> list[Any]:
    """Build one exporter per configured signal using the SDK's environment contract."""
    signals = (
        ("TRACES", "traces", "trace_exporter", "OTLPSpanExporter"),
        ("METRICS", "metrics", "metric_exporter", "OTLPMetricExporter"),
        ("LOGS", "logs", "_log_exporter", "OTLPLogExporter"),
    )
    specific = {name: os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_ENDPOINT") for name, *_ in signals}
    base = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    def headers_for(name: str) -> dict[str, str]:
        headers: dict[str, str] = {}
        for value in (os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", ""),
                      os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_HEADERS", "")):
            for entry in value.split(","):
                key, separator, item = entry.partition("=")
                if separator and key.strip():
                    headers[unquote(key).strip().lower()] = unquote(item).strip()
        return headers

    plans: list[tuple[Any, Optional[str], dict[str, str]]] = []
    for name, path, module, class_name in signals:
        target = specific[name] or base
        if not target and any(specific.values()):
            continue
        protocol = (
            os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_PROTOCOL")
            or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL")
            or "grpc"
        ).lower()
        if protocol == "grpc":
            package = "grpc"
        elif protocol in ("http", "http/protobuf"):
            package = "http"
            if target and not specific[name]:
                target = f"{target.rstrip('/')}/v1/{path}"
        else:
            raise ValueError(f"Unsupported OTLP protocol for {name}")
        exporter_module = importlib.import_module(f"opentelemetry.exporter.otlp.proto.{package}.{module}")
        plans.append((getattr(exporter_module, class_name), target, headers_for(name)))

    exporters: list[Any] = []
    try:
        for exporter_class, target, headers in plans:
            kwargs: dict[str, Any] = {}
            if target:
                kwargs["endpoint"] = target
            if headers:
                kwargs["headers"] = headers
            exporters.append(exporter_class(**kwargs))
    except Exception:
        _shutdown_exporters(exporters)
        raise
    return exporters


def _extension_otlp_exporters(endpoint: Optional[str]) -> list[Any]:
    """Preserve MAF's optional VS Code collector without duplicating the same gRPC destination."""
    port_value = os.environ.get("VS_CODE_EXTENSION_PORT")
    if not port_value:
        return []
    port = int(port_value)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid VS Code telemetry port")
    extension_endpoint = f"http://localhost:{port}"
    signals = (
        ("TRACES", "trace_exporter", "OTLPSpanExporter"),
        ("METRICS", "metric_exporter", "OTLPMetricExporter"),
        ("LOGS", "_log_exporter", "OTLPLogExporter"),
    )
    specific = {name: os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_ENDPOINT") for name, *_ in signals}
    base = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")

    def destination(value: str) -> tuple[str, Optional[str], Optional[int]]:
        parsed = urlsplit(value if "://" in value else f"http://{value}")
        host = parsed.hostname
        if host in ("127.0.0.1", "::1"):
            host = "localhost"
        return parsed.scheme.lower(), host, parsed.port

    target = destination(extension_endpoint)
    plans: list[Any] = []
    for name, module, class_name in signals:
        primary = specific[name] or base
        primary_exists = bool(primary) or not any(specific.values())
        protocol = (
            os.environ.get(f"OTEL_EXPORTER_OTLP_{name}_PROTOCOL")
            or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL")
            or "grpc"
        ).lower()
        if primary_exists and protocol == "grpc" and destination(primary or "http://localhost:4317") == target:
            continue
        exporter_module = importlib.import_module(f"opentelemetry.exporter.otlp.proto.grpc.{module}")
        plans.append(getattr(exporter_module, class_name))

    exporters: list[Any] = []
    try:
        for exporter_class in plans:
            exporters.append(exporter_class(endpoint=extension_endpoint))
    except Exception:
        _shutdown_exporters(exporters)
        raise
    return exporters


def _wrap_exporters(exporters: Sequence[Any], policy: RedactionPolicy, sink: Callable[[str, str], None]) -> list[Any]:
    """Wrap span exporters in the redacting exporter (metric/log exporters pass through)."""
    from opentelemetry.sdk.trace.export import SpanExporter

    wrapped: list[Any] = []
    for exporter in exporters:
        if isinstance(exporter, SpanExporter) or (
            hasattr(exporter, "export") and exporter.__class__.__name__.endswith("SpanExporter")
        ):
            wrapped.append(RedactingSpanExporter(exporter, policy, sink))
        else:
            wrapped.append(exporter)
    return wrapped


def _resolve_connection_string(
    settings: ObservabilitySettings, project_client: Any
) -> tuple[Optional[str], ConnectionSource]:
    global _CACHED_FOUNDRY_CS
    if settings.connection_string is not None:
        return settings.connection_string.get_secret_value(), "env"
    if _CACHED_FOUNDRY_CS:
        return _CACHED_FOUNDRY_CS, "foundry_project"
    if project_client is not None:
        try:
            value = project_client.telemetry.get_application_insights_connection_string()
            if asyncio.iscoroutine(value):
                value.close()
                logger.warning("telemetry.connection_string.async_client use configure_accelerator_observability_async")
                return None, "none"
            if value:
                _CACHED_FOUNDRY_CS = str(value)
                return _CACHED_FOUNDRY_CS, "foundry_project"
        except Exception as exc:
            logger.warning("telemetry.export.failed exporter=foundry_connection_string error=%s", type(exc).__name__)
    return None, "none"


def _instrument_fastapi(fastapi_app: Any, hooks: InitHooks) -> bool:
    """Instrument each application once, independently of process-wide providers."""
    if fastapi_app is None:
        return False
    try:
        if fastapi_app in _INSTRUMENTED_APPS:
            return True
    except TypeError:  # an injected test object need not support weak references
        pass
    try:
        if hooks.instrument_fastapi is not None:
            hooks.instrument_fastapi(fastapi_app)
        else:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            if not getattr(fastapi_app, "_is_instrumented_by_opentelemetry", False):
                try:
                    FastAPIInstrumentor.instrument_app(
                        fastapi_app, excluded_urls="health,readiness", exclude_spans=["send", "receive"]
                    )
                except TypeError:
                    FastAPIInstrumentor.instrument_app(fastapi_app, excluded_urls="health,readiness")
        try:
            _INSTRUMENTED_APPS.add(fastapi_app)
        except TypeError:
            pass
        return True
    except Exception as exc:
        logger.warning("telemetry.instrumentation.failed target=fastapi error=%s", type(exc).__name__)
        return False


def _library_instrumentation(fastapi_app: Any, hooks: InitHooks) -> set[str]:
    done: set[str] = set()
    os.environ.setdefault("AZURE_SDK_TRACING_IMPLEMENTATION", "opentelemetry")
    try:
        from azure.core.settings import settings as azure_settings

        azure_settings.tracing_implementation = "opentelemetry"
        done.add("azure_sdk")
    except Exception as exc:
        logger.warning("telemetry.instrumentation.failed target=azure_sdk error=%s", type(exc).__name__)
    if _instrument_fastapi(fastapi_app, hooks):
        done.add("fastapi")
    try:
        if hooks.instrument_httpx is not None:
            hooks.instrument_httpx()
        else:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

            HTTPXClientInstrumentor().instrument()
        done.add("httpx")
    except Exception as exc:
        logger.warning("telemetry.instrumentation.failed target=httpx error=%s", type(exc).__name__)
    return done


def _force_content_off(sensitive: bool) -> None:
    """Make MAF / SDK env readers agree with the effective guard value."""
    if not sensitive:
        os.environ["ENABLE_SENSITIVE_DATA"] = "false"
        os.environ["OBSERVABILITY_ENABLE_SENSITIVE_DATA"] = "false"
        os.environ["AZURE_TRACING_GEN_AI_CONTENT_RECORDING_ENABLED"] = "false"


# ----------------------------------------------------------------------------------------
# public API
# ----------------------------------------------------------------------------------------


def configure_accelerator_observability(
    *,
    app: str,
    service_name: str,
    service_version: str = "unknown",
    fastapi_app: Any = None,
    project_client: Any = None,
    settings: Optional[ObservabilitySettings] = None,
    extra_views: Sequence[Any] = (),
    hooks: Optional[InitHooks] = None,
    _connection_string_override: Optional[tuple[Optional[str], ConnectionSource]] = None,
) -> ObservabilityHandle:
    """Initialise providers once and instrument each supplied FastAPI app before startup."""
    global _HANDLE
    with _LOCK:
        if _HANDLE is not None:
            if _HANDLE.mode is not ExportMode.NONE:
                _instrument_fastapi(fastapi_app, hooks or InitHooks())
            logger.debug("telemetry.init.skipped reason=already_configured")
            return _HANDLE

        cfg = settings or ObservabilitySettings.from_env()
        h = hooks or InitHooks()
        app_name = coerce_enum(AccelAttr.APP, app)

        # Step 1 - sensitive-data guard (fail closed: this raises, the app must not start).
        sensitive = resolve_sensitive_data(cfg)
        if cfg.enable_sensitive_data_requested and not sensitive:
            logger.warning(
                "telemetry.sensitive_data.forced_off requested=true reason=not_local_or_remote_export"
            )
        _force_content_off(sensitive)

        policy = RedactionPolicy(
            emit_pseudonymous_user_id=cfg.emit_pseudonymous_user_id,
            emit_query_hmac=cfg.emit_query_hmac,
            sensitive_data=sensitive,
        )
        holder: dict[str, Optional[MetricsRegistry]] = {"metrics": None}

        def sink(rule: str, action: str) -> None:
            registry = holder["metrics"]
            if registry is not None:
                registry.count_redaction(rule, action)

        # Step 3 - propagation: tracecontext only, baggage off.
        os.environ["OTEL_PROPAGATORS"] = "tracecontext"
        os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", cfg.semconv_opt_in)
        configure_propagators()

        mode = cfg.export_mode if cfg.enable_instrumentation else ExportMode.NONE
        cs_source: ConnectionSource = "none"
        degraded = False
        instrumented: set[str] = set()
        attrs = _resource_attributes(cfg, service_name, service_version)
        views = build_views(extra_views)

        try:
            if mode is ExportMode.AZURE_MONITOR:
                connection_string, cs_source = _connection_string_override or _resolve_connection_string(cfg, project_client)
                if not connection_string:
                    logger.warning("telemetry.export.failed exporter=azure_monitor error=no_connection_string")
                    mode = ExportMode.OTLP if cfg.otlp_endpoint else ExportMode.NONE
                    degraded = True
                else:
                    _setup_azure_monitor(h, connection_string, attrs, views, policy, sink)
            if mode in (ExportMode.LOCAL, ExportMode.OTLP):
                degraded |= _setup_otlp_or_local(
                    h, cfg, mode, attrs, views, policy, sink, sensitive, service_name, service_version
                )
        except SensitiveDataGuardError:
            raise
        except Exception as exc:  # telemetry fails open
            logger.warning("telemetry.export.failed exporter=%s error=%s", mode.value, type(exc).__name__)
            mode, degraded = ExportMode.NONE, True

        if mode is not ExportMode.NONE:
            try:
                _enable_maf(h, sensitive)
                instrumented.add("maf")
            except SensitiveDataGuardError:
                raise
            except Exception as exc:
                # Providers already exist; do not report NONE while they may still export.
                logger.warning("telemetry.instrumentation.failed target=maf error=%s", type(exc).__name__)
                degraded = True

        if mode is not ExportMode.NONE:
            instrumented |= _library_instrumentation(fastapi_app, h)
        instrumented.add("websocket")

        if h.configure_logs:
            try:
                configure_logging(policy)
            except Exception as exc:
                logger.warning("telemetry.export.failed exporter=logging error=%s", type(exc).__name__)

        registry = None
        try:
            meter = h.get_meter() if h.get_meter else _default_meter()
            registry = MetricsRegistry(meter, app=app_name)
            holder["metrics"] = registry
        except Exception as exc:
            logger.warning("telemetry.export.failed exporter=metrics error=%s", type(exc).__name__)

        handle = ObservabilityHandle(
            mode=mode,
            sensitive_data=sensitive,
            connection_string_source=cs_source,
            instrumented=frozenset(instrumented),
            app=app_name,
            degraded=degraded,
            metrics=registry,
        )
        _HANDLE = handle
        # Step 9 - one telemetry.init record (no connection string, ever).
        logger.info(
            "telemetry.init mode=%s sensitive_data=%s sampler=%s instrumented=%s degraded=%s",
            mode.value, sensitive, f"{cfg.sampler}:{cfg.sampler_arg}", sorted(instrumented), degraded,
        )
        return handle


async def configure_accelerator_observability_async(
    *, project_client: Any = None, settings: Optional[ObservabilitySettings] = None, **kwargs: Any
) -> ObservabilityHandle:
    """Async-client variant: awaits ``project_client.telemetry.get_application_insights_connection_string()``."""
    global _CACHED_FOUNDRY_CS
    cfg = settings or ObservabilitySettings.from_env()
    override: Optional[tuple[Optional[str], ConnectionSource]] = None
    if cfg.connection_string is None and project_client is not None and _HANDLE is None:
        try:
            value = project_client.telemetry.get_application_insights_connection_string()
            if asyncio.iscoroutine(value):
                value = await value
            if value:
                _CACHED_FOUNDRY_CS = str(value)
                override = (_CACHED_FOUNDRY_CS, "foundry_project")
        except Exception as exc:
            logger.warning("telemetry.export.failed exporter=foundry_connection_string error=%s", type(exc).__name__)
    return configure_accelerator_observability(
        settings=cfg, project_client=None, _connection_string_override=override, **kwargs
    )


def _default_meter() -> Any:
    from opentelemetry import metrics

    return metrics.get_meter("accelerator_common")


def _setup_azure_monitor(
    h: InitHooks, connection_string: str, attrs: dict[str, str], views: Sequence[Any],
    policy: RedactionPolicy, sink: Callable[[str, str], None],
) -> None:
    configure = h.configure_azure_monitor
    if configure is None:
        from azure.monitor.opentelemetry import configure_azure_monitor as configure
    if h.build_credential is not None:
        credential = h.build_credential()
    else:
        from accelerator_common.identity.credentials import build_credential

        credential = build_credential()
    configure(
        connection_string=connection_string,
        credential=credential,
        resource=_build_resource(attrs),
        views=list(views),
        span_processors=[RedactingSpanProcessor(policy, sink)],
    )


def _setup_otlp_or_local(
    h: InitHooks, cfg: ObservabilitySettings, mode: ExportMode, attrs: dict[str, str], views: Sequence[Any],
    policy: RedactionPolicy, sink: Callable[[str, str], None], sensitive: bool, service_name: str, service_version: str,
) -> bool:
    degraded = False
    builder = h.build_otlp_exporters or _default_otlp_exporters
    try:
        raw_exporters = list(builder(cfg.otlp_endpoint))
    except ImportError:
        if mode is not ExportMode.LOCAL or not cfg.is_local:
            raise
        logger.warning("telemetry.export.failed exporter=otlp error=ImportError")
        raw_exporters, degraded = [], True
    try:
        if h.build_otlp_exporters is None:
            try:
                raw_exporters.extend(_extension_otlp_exporters(cfg.otlp_endpoint))
            except ImportError:
                logger.warning("telemetry.export.failed exporter=vscode_otlp error=ImportError")
                degraded = True
        if mode is ExportMode.LOCAL and cfg.is_local:
            from opentelemetry.sdk._logs.export import ConsoleLogRecordExporter
            from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter

            raw_exporters.extend((ConsoleSpanExporter(), ConsoleMetricExporter(), ConsoleLogRecordExporter()))
        if not raw_exporters:
            raise RuntimeError("No configured telemetry exporters are available")
        exporters = _wrap_exporters(raw_exporters, policy, sink)
        if h.configure_otel_providers is not None:
            h.configure_otel_providers(
                service_name=service_name,
                service_version=service_version,
                resource_attributes=dict(attrs),
                enable_sensitive_data=sensitive,
                enable_console_exporters=False,
                otel_semconv_stability_opt_in=cfg.semconv_opt_in,
                exporters=exporters,
                views=list(views),
            )
        else:
            _configure_explicit_otel_providers(exporters, attrs, views, policy, sink)
    except Exception:
        _shutdown_exporters(raw_exporters)
        raise
    return degraded


def _configure_explicit_otel_providers(
    exporters: Sequence[Any], attrs: dict[str, str], views: Sequence[Any],
    policy: RedactionPolicy, sink: Callable[[str, str], None],
) -> None:
    """Use MAF's supported externally configured-provider path, without its auto exporters."""
    from opentelemetry import _logs, metrics, trace
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import MetricExporter, PeriodicExportingMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

    span_exporters = [exporter for exporter in exporters if isinstance(exporter, SpanExporter)]
    metric_exporters = [exporter for exporter in exporters if isinstance(exporter, MetricExporter)]
    log_exporters = [exporter for exporter in exporters if isinstance(exporter, LogRecordExporter)]
    if not (span_exporters or metric_exporters or log_exporters):
        raise RuntimeError("No supported telemetry exporters are available")
    resource = _build_resource({**attrs, "microsoft.agent-framework": "True"})
    created: list[Any] = []
    log_provider = None
    try:
        if span_exporters:
            tracer_provider = TracerProvider(resource=resource)
            created.append(tracer_provider)
            tracer_provider.add_span_processor(RedactingSpanProcessor(policy, sink))
            for exporter in span_exporters:
                tracer_provider.add_span_processor(BatchSpanProcessor(exporter))
            trace.set_tracer_provider(tracer_provider)
            if trace.get_tracer_provider() is not tracer_provider:
                raise RuntimeError("A tracer provider is already configured")
        if metric_exporters:
            meter_provider = MeterProvider(
                resource=resource,
                views=list(views),
                metric_readers=[PeriodicExportingMetricReader(exporter, export_interval_millis=5000)
                                for exporter in metric_exporters],
            )
            created.append(meter_provider)
            metrics.set_meter_provider(meter_provider)
            if metrics.get_meter_provider() is not meter_provider:
                raise RuntimeError("A meter provider is already configured")
        if log_exporters:
            log_provider = LoggerProvider(resource=resource)
            created.append(log_provider)
            for exporter in log_exporters:
                log_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
            _logs.set_logger_provider(log_provider)
            if _logs.get_logger_provider() is not log_provider:
                raise RuntimeError("A log provider is already configured")
    except Exception:
        for provider in reversed(created):
            provider.shutdown()
        raise
    if log_provider is not None:
        handler = LoggingHandler(logger_provider=log_provider)
        handler.addFilter(RedactingLogFilter(policy))
        logging.getLogger("agent_framework").addHandler(handler)


def _enable_maf(h: InitHooks, sensitive: bool) -> None:
    enable = h.enable_instrumentation
    if enable is None:
        from agent_framework.observability import enable_instrumentation as enable
    enable(enable_sensitive_data=sensitive)


def current_handle() -> Optional[ObservabilityHandle]:
    return _HANDLE


def shutdown_observability(timeout_s: float = 5.0) -> None:
    """Flush then shut down tracer/meter/logger providers (<= ``timeout_s``); never raises."""
    global _HANDLE
    with _LOCK:
        timeout = max(timeout_s, 0.1)
        deadline = time.monotonic() + timeout
        try:
            from opentelemetry import _logs, metrics, trace

            providers = (trace.get_tracer_provider(), metrics.get_meter_provider(), _logs.get_logger_provider())

            def invoke(provider: Any, name: str, args: tuple[Any, ...]) -> None:
                fn = getattr(provider, name, None)
                if callable(fn):
                    try:
                        fn(*args)
                    except Exception as exc:
                        logger.warning("telemetry.export.failed exporter=shutdown error=%s", type(exc).__name__)

            flushers = [
                threading.Thread(target=invoke, args=(provider, "force_flush", (int(timeout * 500),)), daemon=True)
                for provider in providers
            ]
            for worker in flushers:
                worker.start()
            flush_deadline = time.monotonic() + timeout / 2
            for worker in flushers:
                worker.join(max(0, flush_deadline - time.monotonic()))

            closers = [
                threading.Thread(target=invoke, args=(provider, "shutdown", ()), daemon=True)
                for provider in providers
            ]
            for worker in closers:
                worker.start()
            for worker in closers:
                worker.join(max(0, deadline - time.monotonic()))
            if any(worker.is_alive() for worker in (*flushers, *closers)):
                logger.warning("telemetry.export.failed exporter=shutdown error=timeout")
        except Exception as exc:
            logger.warning("telemetry.export.failed exporter=shutdown error=%s", type(exc).__name__)
        _HANDLE = None


def reset_for_tests() -> None:
    """Forget the process-global handle (tests only; does not tear down providers)."""
    global _HANDLE, _CACHED_FOUNDRY_CS
    with _LOCK:
        _HANDLE = None
        _CACHED_FOUNDRY_CS = None
        _INSTRUMENTED_APPS.clear()


def get_tracer(name: str = "accelerator_common"):
    from opentelemetry import trace

    return trace.get_tracer(name)


def get_meter(name: str = "accelerator_common"):
    from opentelemetry import metrics

    return metrics.get_meter(name)
