"""Observability settings (plan section 1.6) with legacy-alias mapping and stricter-wins.

``ENABLE_SENSITIVE_DATA`` is the single content switch. The legacy name
``OBSERVABILITY_ENABLE_SENSITIVE_DATA`` is accepted with a deprecation warning; if any sensitive
switch is ``false`` the effective value is ``false``. ``APIM_APPLICATION_INSIGHTS_KEY`` (an
instrumentation key) is ignored and flagged for removal.

Council COND-PRIV-07 / COND-PRIV-08: ``OBS_EMIT_PSEUDONYMOUS_USER_ID`` and
``OBS_EMIT_QUERY_HMAC`` default to ``false`` and are forced ``false`` in production profiles.
"""

from __future__ import annotations

import logging
import os
from enum import Enum
from typing import Mapping, Optional

from pydantic import BaseModel, ConfigDict, SecretStr

from accelerator_common.settings.feature_flags import parse_bool, resolve_flag

logger = logging.getLogger(__name__)

LOCAL_ENVIRONMENTS = frozenset({"local"})
PRODUCTION_LIKE = frozenset({"production", "prod", "staging", "stg"})
LEGACY_IGNORED = ("APIM_APPLICATION_INSIGHTS_KEY",)


class ExportMode(str, Enum):
    AZURE_MONITOR = "azure_monitor"
    OTLP = "otlp"
    LOCAL = "local"
    NONE = "none"


class SensitiveDataGuardError(RuntimeError):
    """Startup refused: sensitive-data capture was requested outside the local profile."""


class ObservabilitySettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    obs_environment: str = "production"
    export_mode: ExportMode = ExportMode.AZURE_MONITOR
    enable_instrumentation: bool = True
    enable_sensitive_data_requested: bool = False
    connection_string: Optional[SecretStr] = None
    otlp_endpoint: Optional[str] = None
    semconv_opt_in: str = "gen_ai_latest_experimental"
    sampler: str = "parentbased_traceidratio"
    sampler_arg: str = "1.0"
    emit_pseudonymous_user_id: bool = False
    emit_query_hmac: bool = False
    redaction_hmac_key_ref: Optional[str] = None
    run_kind: str = "production"

    @property
    def is_local(self) -> bool:
        return self.obs_environment in LOCAL_ENVIRONMENTS

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "ObservabilitySettings":
        source: Mapping[str, str] = os.environ if env is None else env
        obs_env = (source.get("OBS_ENVIRONMENT") or "production").strip().lower()
        is_local = obs_env in LOCAL_ENVIRONMENTS

        raw_mode = (source.get("OBS_EXPORT_MODE") or "").strip().lower()
        if raw_mode:
            try:
                mode = ExportMode(raw_mode)
            except ValueError:
                logger.warning("obs.export_mode.unknown value=%s effective=none", raw_mode)
                mode = ExportMode.NONE
        else:
            mode = ExportMode.LOCAL if is_local else ExportMode.AZURE_MONITOR

        for ignored in LEGACY_IGNORED:
            if source.get(ignored):
                logger.warning("obs.legacy_setting.ignored name=%s (instrumentation keys are not used)", ignored)

        # Stricter wins: any false sensitive switch makes the effective request false.
        sensitive = resolve_flag(
            source,
            "ENABLE_SENSITIVE_DATA",
            default=False,
            aliases=("OBSERVABILITY_ENABLE_SENSITIVE_DATA",),
        )
        instrumentation = resolve_flag(
            source,
            "ENABLE_INSTRUMENTATION",
            default=True,
            aliases=("ENABLE_AGENT_TELEMETRY", "ENABLE_APPLICATION_INSIGHTS_EXPORT"),
        )

        # COND-PRIV-07 / COND-PRIV-08: opt-in correlation values, never in production profiles.
        emit_user = bool(parse_bool(source.get("OBS_EMIT_PSEUDONYMOUS_USER_ID")))
        emit_hmac = bool(parse_bool(source.get("OBS_EMIT_QUERY_HMAC")))
        if obs_env in PRODUCTION_LIKE and (emit_user or emit_hmac):
            logger.warning("obs.correlation_ids.forced_off obs_environment=%s", obs_env)
            emit_user = emit_hmac = False

        cs = source.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
        return cls(
            obs_environment=obs_env,
            export_mode=mode,
            enable_instrumentation=instrumentation,
            enable_sensitive_data_requested=sensitive,
            connection_string=SecretStr(cs) if cs else None,
            otlp_endpoint=(source.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None),
            semconv_opt_in=source.get("OTEL_SEMCONV_STABILITY_OPT_IN") or "gen_ai_latest_experimental",
            sampler=source.get("OTEL_TRACES_SAMPLER") or "parentbased_traceidratio",
            sampler_arg=source.get("OTEL_TRACES_SAMPLER_ARG") or "1.0",
            emit_pseudonymous_user_id=emit_user,
            emit_query_hmac=emit_hmac,
            redaction_hmac_key_ref=(source.get("OBS_REDACTION_HMAC_KEY_REF") or None),
            run_kind=(source.get("ACCEL_RUN_KIND") or "production").strip().lower(),
        )


def resolve_sensitive_data(settings: ObservabilitySettings) -> bool:
    """Startup guard (plan 1.4 step 1; Council COND-PRIV-07).

    ``True`` is honored only when ``OBS_ENVIRONMENT=local`` **and** the export stays local/none.
    Outside local the request is forced off with a warning; if a remote exporter is also
    configured the process refuses to start (:class:`SensitiveDataGuardError`).
    """
    if not settings.enable_sensitive_data_requested:
        return False
    local_export = settings.export_mode in (ExportMode.LOCAL, ExportMode.NONE)
    if settings.is_local and local_export:
        return True
    remote = settings.export_mode in (ExportMode.AZURE_MONITOR, ExportMode.OTLP)
    if remote or not settings.is_local:
        if remote:
            raise SensitiveDataGuardError(
                "ENABLE_SENSITIVE_DATA=true is only allowed with OBS_ENVIRONMENT=local and a local exporter "
                f"(OBS_ENVIRONMENT={settings.obs_environment}, OBS_EXPORT_MODE={settings.export_mode.value})"
            )
        logger.warning(
            "telemetry.sensitive_data.forced_off requested=true reason=not_local obs_environment=%s",
            settings.obs_environment,
        )
    return False
