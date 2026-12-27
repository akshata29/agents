"""Process-level runtime helpers: observability via ``accelerator_common`` (idempotent)."""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

APP_NAME = "patterns"
SERVICE_NAME = "patterns-backend"
SERVICE_VERSION = "2.0.0"


def init_observability(fastapi_app: Optional[Any] = None) -> Any:
    """Configure OpenTelemetry once per process through ``accelerator_common``.

    Replaces the pre-GA ``agent_framework.observability`` setup helper. The shared
    initialiser enables MAF instrumentation, redaction and (outside ``OBS_ENVIRONMENT=local``) Azure
    Monitor export; sensitive-data capture stays off unless local. A guard error (sensitive data
    requested outside local) is allowed to propagate: the app must not start in that state.
    Any other initialisation failure degrades to no telemetry instead of blocking the pattern.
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
        logger.warning("patterns.observability.degraded error=%s", type(exc).__name__)
        return None
