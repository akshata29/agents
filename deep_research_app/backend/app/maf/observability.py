"""Deep Research telemetry: shared accelerator initialiser plus a thin structured-log facade.

Telemetry is configured once per process through ``accelerator_common.observability`` (MAF
instrumentation, redaction, Azure Monitor export outside ``OBS_ENVIRONMENT=local``). Nothing here
logs prompts, topics, document names, URL queries or exception messages: only counts, durations,
identifiers and exception *types* (Council conditions COND-PRIV-07/08).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import structlog

from .settings import Settings

APP_NAME = "deep_research"
SERVICE_NAME = "deepresearch-backend"
SERVICE_VERSION = "2.0.0"

logger = structlog.get_logger(__name__)
_stdlib_logger = logging.getLogger(__name__)


def init_observability(fastapi_app: Optional[Any] = None) -> Any:
    """Configure OpenTelemetry once per process through ``accelerator_common``.

    A sensitive-data guard error (content capture requested outside local) propagates: the app
    must not start in that state. Any other initialisation failure degrades to no telemetry
    rather than blocking research; only the exception type is logged.
    """
    from accelerator_common.observability import SensitiveDataGuardError, configure_accelerator_observability

    try:
        return configure_accelerator_observability(
            app=APP_NAME,
            service_name=SERVICE_NAME,
            service_version=SERVICE_VERSION,
            fastapi_app=fastapi_app,
        )
    except SensitiveDataGuardError:
        raise
    except Exception as exc:  # pragma: no cover - environment dependent
        _stdlib_logger.warning("deep_research.observability.degraded error=%s", type(exc).__name__)
        return None


class ObservabilityService:
    """Thin async-friendly facade for execution-scoped structured events.

    Method names are unchanged for the orchestrator and routes; the implementation never records
    an exception message (only its type), so provider error text cannot leak into logs.
    """

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings
        self._metadata: Dict[str, Any] = {}

    async def initialize(self) -> None:  # pragma: no cover - keeps the async signature
        logger.info("Observability service initialised")

    async def shutdown(self) -> None:  # pragma: no cover - keeps the async signature
        logger.info("Observability service shutdown")

    def set_execution_metadata(self, **metadata: Any) -> None:
        """Store execution-scoped metadata (ids/counts only) to enrich subsequent events."""
        self._metadata.update(metadata)

    def record_event(self, name: str, **properties: Any) -> None:
        logger.info("Telemetry event", telemetry_event=name, **{**self._metadata, **properties})

    def record_error(self, name: str, error: BaseException, **properties: Any) -> None:
        logger.error(
            "Telemetry error",
            telemetry_event=name,
            error_type=type(error).__name__,
            **{**self._metadata, **properties},
        )

    def track_metric(self, name: str, value: float, **properties: Any) -> None:
        logger.info("Telemetry metric", metric=name, value=value, **{**self._metadata, **properties})


__all__ = ["ObservabilityService", "init_observability", "APP_NAME", "SERVICE_NAME", "SERVICE_VERSION"]
