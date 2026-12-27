"""Advisor telemetry: the shared accelerator initialiser and nothing else (P02-T04).

Telemetry is configured once per process through ``accelerator_common.observability`` (GA MAF instrumentation, the
shared redaction policy, Azure Monitor export outside ``OBS_ENVIRONMENT=local``). Advisor code logs only reason codes,
counts, durations, identifiers and exception *types* - never transcript text, prompts, model output, speaker names,
exception messages or SDK payloads (Council conditions COND-PRIV-01/07/08).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from . import __version__

APP_NAME = "advisor"  # a member of the shared ``accel.app`` enum
SERVICE_NAME = "advisor-backend"
SERVICE_VERSION = __version__

_stdlib_logger = logging.getLogger(__name__)


def init_observability(fastapi_app: Optional[Any] = None) -> Any:
    """Configure OpenTelemetry once per process (idempotent) through ``accelerator_common``.

    A sensitive-data guard error (content capture requested outside local development) propagates: the application
    must not start in that state. Any other initialisation failure degrades to no telemetry rather than blocking the
    advisor; only the exception type is logged.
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
        _stdlib_logger.warning("advisor.observability.degraded error=%s", type(exc).__name__)
        return None


__all__ = ["APP_NAME", "SERVICE_NAME", "SERVICE_VERSION", "init_observability"]
