"""Deprecated compatibility shims so Wave 1 call sites do not churn (observability plan 1.7).

Both shims delegate to the unified initializer and the allow-listed helpers. They are removed in
Wave 3 (P06) once P02 has migrated every caller.

* :class:`ObservabilityService` mirrors ``deep_research_app.../maf/observability.py``:
  ``initialize/shutdown/set_execution_metadata/record_event/record_error/track_metric``.
  ``**properties`` are filtered through the attribute registry; unknown keys are dropped and
  counted in M12.
* :func:`get_telemetry` / :class:`TelemetryService` mirror
  ``finagent_dynamic_app/.../infra/telemetry.py``: ``get_telemetry().get_tracer(name)`` only.
"""

from __future__ import annotations

import logging
import warnings
from typing import Any, Optional

from accelerator_common.observability.attributes import ATTRIBUTE_REGISTRY
from accelerator_common.observability.otel import (
    configure_accelerator_observability,
    current_handle,
    get_tracer,
    shutdown_observability,
)
from accelerator_common.observability.redaction import RedactionPolicy, redact_attributes

logger = logging.getLogger("accelerator_common.observability.compat")


def _deprecated(name: str) -> None:
    warnings.warn(
        f"{name} is a deprecated compatibility shim; use accelerator_common.observability directly",
        DeprecationWarning,
        stacklevel=3,
    )


class ObservabilityService:
    """Deprecated: signature-compatible with the deep_research ``ObservabilityService``."""

    def __init__(self, settings: Any = None, *, app: str = "deep_research", service_name: str = "deepresearch-backend") -> None:
        _deprecated("ObservabilityService")
        self._settings = settings
        self._app = app
        self._service_name = service_name
        self._metadata: dict[str, Any] = {}

    async def initialize(self) -> None:
        configure_accelerator_observability(app=self._app, service_name=self._service_name)

    async def shutdown(self) -> None:
        shutdown_observability()

    def set_execution_metadata(self, **metadata: Any) -> None:
        clean, _ = redact_attributes(metadata, RedactionPolicy())
        self._metadata = {k: v for k, v in clean.items() if k in ATTRIBUTE_REGISTRY}

    def _filtered(self, properties: dict[str, Any]) -> dict[str, Any]:
        clean, _ = redact_attributes(properties, RedactionPolicy())
        allowed = {k: v for k, v in clean.items() if k in ATTRIBUTE_REGISTRY}
        dropped = len(properties) - len(allowed)
        handle = current_handle()
        if dropped and handle is not None and handle.metrics is not None:
            handle.metrics.record("M12", dropped, {"accel.redaction.rule": "unregistered"})
        return allowed

    def record_event(self, name: str, **properties: Any) -> None:
        logger.info("telemetry.event name=%s", name if name.replace("_", "").replace(".", "").isalnum() else "other",
                    extra={**self._metadata, **self._filtered(properties)})

    def record_error(self, name: str, error: Exception, **properties: Any) -> None:
        logger.error("telemetry.error name=%s error.type=%s", name if name.isidentifier() else "other", type(error).__name__,
                     extra=self._filtered(properties))

    def track_metric(self, name: str, value: float, **properties: Any) -> None:
        handle = current_handle()
        if handle is None or handle.metrics is None:
            return
        from accelerator_common.observability.metrics import METRIC_BY_NAME

        spec = METRIC_BY_NAME.get(name)
        if spec is not None:
            handle.metrics.record(spec.id, value, self._filtered(properties))


class TelemetryService:
    """Deprecated: signature-compatible subset of the finagent ``TelemetryService``."""

    def __init__(self, settings: Any = None) -> None:
        _deprecated("TelemetryService")
        self._settings = settings

    def initialize(self, app: Any = None, *, service_name: str = "finagent-backend") -> None:
        configure_accelerator_observability(app="finagent", service_name=service_name, fastapi_app=app)

    def get_tracer(self, name: str = "finagent"):
        return get_tracer(name)

    def shutdown(self) -> None:
        shutdown_observability()


def get_telemetry(settings: Optional[Any] = None) -> TelemetryService:
    return TelemetryService(settings)
