"""accelerator_common.observability: unified OpenTelemetry contract for every accelerator app."""

from accelerator_common.observability.attributes import ATTRIBUTE_REGISTRY, AccelAttr, coerce_enum
from accelerator_common.observability.audit_link import SENTINEL_TRACE_LINK, TraceLink, current_trace_link
from accelerator_common.observability.compat import ObservabilityService, TelemetryService, get_telemetry
from accelerator_common.observability.metrics import METRICS, MetricsRegistry, build_views
from accelerator_common.observability.otel import (
    InitHooks,
    ObservabilityHandle,
    configure_accelerator_observability,
    configure_accelerator_observability_async,
    current_handle,
    get_meter,
    get_tracer,
    shutdown_observability,
)
from accelerator_common.observability.redaction import (
    RedactingLogFilter,
    RedactingSpanProcessor,
    RedactionPolicy,
    redact_attributes,
    safe_attrs,
    scrub_text,
)
from accelerator_common.observability.settings import (
    ExportMode,
    ObservabilitySettings,
    SensitiveDataGuardError,
    resolve_sensitive_data,
)

#: ``trace_link`` is the short alias used in the plan's re-export list.
trace_link = current_trace_link

__all__ = [
    "ATTRIBUTE_REGISTRY",
    "METRICS",
    "SENTINEL_TRACE_LINK",
    "AccelAttr",
    "ExportMode",
    "InitHooks",
    "MetricsRegistry",
    "ObservabilityHandle",
    "ObservabilityService",
    "ObservabilitySettings",
    "RedactingLogFilter",
    "RedactingSpanProcessor",
    "RedactionPolicy",
    "SensitiveDataGuardError",
    "TelemetryService",
    "TraceLink",
    "build_views",
    "coerce_enum",
    "configure_accelerator_observability",
    "configure_accelerator_observability_async",
    "current_handle",
    "current_trace_link",
    "get_meter",
    "get_telemetry",
    "get_tracer",
    "redact_attributes",
    "resolve_sensitive_data",
    "safe_attrs",
    "scrub_text",
    "shutdown_observability",
    "trace_link",
]
