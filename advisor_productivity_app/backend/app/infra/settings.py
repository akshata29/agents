"""Advisor Productivity settings: keyless, explicit and fail-closed (P02-T04).

There is deliberately **no API-key, no connection-string and no client-secret setting** for any Azure service.
Model calls go through the shared ``FoundryRuntimeFactory`` (Entra token -> APIM AI gateway), Speech and Azure
AI Language authenticate with a Microsoft Entra token credential, and Cosmos DB uses the shared keyless
credential. A leaked key variable is therefore ignored (``extra="ignore"``) instead of being parsed, and the
shared G2-style tests in ``tests/test_advisor_g2_gate.py`` fail the build if one is ever reintroduced.

Cosmos topology (explicit, never guessed)
-----------------------------------------
* **State (read + write):** ``ADVISOR_STATE_DATABASE`` / ``ADVISOR_STATE_CONTAINER``. The defaults are the
  deployed Caldova resources (database ``accelerator_state``, container ``advisor_sessions``, partition key
  ``/session_id``). The app never creates a database or container.
* **Legacy location:** the former ``advisor_productivity`` / ``sessions`` container is **not read** by this
  release. Legacy documents may hold raw transcripts and client names, so no dual-read fallback is retained.
  ``COSMOS_DB_DATABASE`` / ``COSMOS_DB_CONTAINER`` are ignored.

Speech / Language endpoints
---------------------------
Both services must be reached through their *custom-subdomain* endpoint
(``https://<name>.cognitiveservices.azure.com/``): Microsoft Entra token authentication is not available on the
regional shared endpoints. A regional endpoint (or anything that is not a custom-subdomain URL) is rejected at
start-up instead of failing later with an opaque ``401``.

Fail-closed switches
--------------------
In any production-like process ``COMPLIANCE_MODE_ENABLED`` and ``REQUIRE_RECOMMENDATION_APPROVAL`` must be
``true``, the PII local-development fallback and the development sample user must be off, and the process
refuses to start otherwise. "Local development" is the explicit combination ``OBS_ENVIRONMENT=local`` **and**
``ENVIRONMENT=development``; the deployed container apps set ``OBS_ENVIRONMENT=production``.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Union
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..privacy.validators import ALLOWABLE_CATEGORIES

#: Hosts that accept Microsoft Entra token authentication for Speech / Language (custom subdomain only).
_COGNITIVE_SUFFIXES = (
    ".cognitiveservices.azure.com",
    ".cognitiveservices.azure.us",
    ".cognitiveservices.azure.cn",
)
_DEV_ENVIRONMENTS = frozenset({"development", "dev", "local", "test"})


def _csv_list(value: Union[str, List[str], None]) -> List[str]:
    """Accept a comma-separated string (the usual env form) or a list; return trimmed non-empty items."""
    if value is None:
        return []
    items = value.split(",") if isinstance(value, str) else [str(item) for item in value]
    return [item.strip() for item in items if item and item.strip()]


def _custom_domain_endpoint(value: Optional[str], name: str) -> Optional[str]:
    """Normalise a Speech/Language endpoint; reject keys, regional endpoints and credentials-in-URL."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.query:
        raise ValueError(f"{name} must be an https://<custom-subdomain>.cognitiveservices.azure.com/ endpoint")
    if not any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _COGNITIVE_SUFFIXES):
        raise ValueError(
            f"{name} must be a custom-subdomain endpoint (<name>.cognitiveservices.azure.com); regional/shared "
            "endpoints do not support Microsoft Entra token authentication"
        )
    return f"https://{host}/"


class Settings(BaseSettings):
    """Typed, keyless configuration surface for the Advisor Productivity backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
        # A rejected value (for example a key pasted into an endpoint variable) must never be echoed back.
        hide_input_in_errors=True,
    )

    # --- Runtime environment ---------------------------------------------------------------------------
    environment: str = Field(default="production", validation_alias="ENVIRONMENT")
    obs_environment: str = Field(default="production", validation_alias="OBS_ENVIRONMENT")
    # Development sample user (shared identity module decides; this flag only lets start-up refuse it in prod).
    allow_dev_sample_user: bool = Field(default=False, validation_alias="ALLOW_DEV_SAMPLE_USER")

    # --- Foundry / APIM AI gateway (model access is keyless Entra) -------------------------------------
    foundry_project_endpoint: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_AI_PROJECT_ENDPOINT", "FOUNDRY_PROJECT_ENDPOINT"),
    )
    apim_gateway_url: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_URL")
    # Entra v2 scope for the gateway app: "<gateway-app-id>/.default" (or an audience to derive it from).
    apim_audience_scope: Optional[str] = Field(default=None, validation_alias="APIM_AUDIENCE_SCOPE")
    apim_gateway_audience: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_AUDIENCE")

    # Reasoning-class model roles (P01-T01). Caldova GA aliases; override per environment.
    model_planner: str = Field(default="gpt-5.4", validation_alias="MODEL_PLANNER")
    model_specialist: str = Field(default="gpt-5.4", validation_alias="MODEL_SPECIALIST")
    model_synthesizer: str = Field(default="gpt-5.6-sol", validation_alias="MODEL_SYNTHESIZER")
    model_fast: str = Field(default="gpt-5.4-mini", validation_alias="MODEL_FAST")
    model_router: str = Field(default="model-router", validation_alias="MODEL_ROUTER")

    # --- Identity (user-assigned managed identity client id; no secret) --------------------------------
    azure_tenant_id: Optional[str] = Field(default=None, validation_alias="AZURE_TENANT_ID")
    azure_client_id: Optional[str] = Field(default=None, validation_alias="AZURE_CLIENT_ID")

    # --- Azure AI Speech (Entra token auth, custom-subdomain endpoint) ---------------------------------
    speech_endpoint: Optional[str] = Field(default=None, validation_alias="SPEECH_ENDPOINT")
    azure_speech_language: str = Field(default="en-US", validation_alias="AZURE_SPEECH_LANGUAGE")
    # Speaker diarization is NOT implemented: speaker labels are a keyword heuristic (advisor/client/unknown). The
    # flag is kept so an existing environment value is accepted; setting it only produces a start-up warning.
    enable_speaker_diarization: bool = Field(default=False, validation_alias="ENABLE_SPEAKER_DIARIZATION")
    enable_real_time_transcription: bool = Field(default=True, validation_alias="ENABLE_REAL_TIME_TRANSCRIPTION")

    # --- Azure AI Language managed PII redaction (Entra token auth, custom-subdomain endpoint) ---------
    language_endpoint: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("LANGUAGE_ENDPOINT", "AZURE_LANGUAGE_ENDPOINT")
    )
    # Explicit local-development fallback to the deterministic regex redactor (labelled "local_dev_regex",
    # never reported as managed redaction). Start-up refuses it in any production-like process.
    pii_allow_local_dev_fallback: bool = Field(default=False, validation_alias="PII_ALLOW_LOCAL_DEV_FALLBACK")
    # Low-sensitivity managed categories a data-protection owner has *explicitly* approved to pass through
    # (subset of organization/datetime/persontype/url). Default empty = redact every category the service returns.
    pii_allowed_categories: Union[str, List[str]] = Field(default="", validation_alias="PII_ALLOWED_CATEGORIES")
    pii_request_timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0, validation_alias="PII_REQUEST_TIMEOUT_SECONDS")
    # Consecutive quarantined live segments after which a capture session is stopped (fail-closed).
    pii_max_consecutive_failures: int = Field(default=3, ge=1, le=50, validation_alias="PII_MAX_CONSECUTIVE_FAILURES")

    # --- Cosmos DB (keyless; see module docstring for the topology) -------------------------------------
    cosmos_endpoint: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("COSMOSDB_ENDPOINT", "COSMOS_ENDPOINT")
    )
    state_database: str = Field(default="accelerator_state", validation_alias="ADVISOR_STATE_DATABASE")
    state_container: str = Field(default="advisor_sessions", validation_alias="ADVISOR_STATE_CONTAINER")

    # --- HTTP -------------------------------------------------------------------------------------------
    backend_host: str = Field(default="0.0.0.0", validation_alias="BACKEND_HOST")
    backend_port: int = Field(default=8000, validation_alias="BACKEND_PORT")
    cors_origins: Union[str, List[str]] = Field(
        default="http://localhost:5173,http://localhost:3000", validation_alias="CORS_ORIGINS"
    )
    max_upload_size: int = Field(default=524288000, validation_alias="MAX_UPLOAD_SIZE")  # 500 MB for long sessions
    # Upper bound on client-supplied text per request (every request is redacted server-side before any model sees it).
    max_request_text_chars: int = Field(default=200000, ge=1000, le=2000000, validation_alias="MAX_REQUEST_TEXT_CHARS")
    # Per model call (seconds). A hung model call must not hang a request or a live capture session.
    llm_timeout_seconds: float = Field(default=90.0, ge=5.0, le=600.0, validation_alias="LLM_TIMEOUT_SECONDS")

    # --- Analysis behaviour ------------------------------------------------------------------------------
    sentiment_analysis_enabled: bool = Field(default=True, validation_alias="SENTIMENT_ANALYSIS_ENABLED")
    sentiment_window_seconds: int = Field(default=30, validation_alias="SENTIMENT_WINDOW_SECONDS")
    # Cost/noise control for the per-segment sentiment + entity calls only ("okay", "yes"). It is NOT a trigger for
    # recommendations: those are produced only by an explicit request and need a confirmed structured profile.
    min_words_for_analysis: int = Field(default=5, ge=1, le=50, validation_alias="MIN_WORDS_FOR_ANALYSIS")
    recommendation_enabled: bool = Field(default=True, validation_alias="RECOMMENDATION_ENABLED")
    recommendation_confidence_threshold: float = Field(
        default=0.7, validation_alias="RECOMMENDATION_CONFIDENCE_THRESHOLD"
    )
    max_recommendations_per_session: int = Field(default=10, validation_alias="MAX_RECOMMENDATIONS_PER_SESSION")
    enabled_recommendation_types: Union[str, List[str]] = Field(
        default=[
            "portfolio_allocation",
            "risk_mitigation",
            "retirement_planning",
            "rebalancing",
            "product_suggestion",
        ],
        validation_alias="ENABLED_RECOMMENDATION_TYPES",
    )
    enable_auto_summarization: bool = Field(default=True, validation_alias="ENABLE_AUTO_SUMMARIZATION")
    default_summary_type: str = Field(default="detailed", validation_alias="DEFAULT_SUMMARY_TYPE")
    default_summary_persona: str = Field(default="advisor", validation_alias="DEFAULT_SUMMARY_PERSONA")
    max_session_duration_hours: int = Field(default=4, validation_alias="MAX_SESSION_DURATION_HOURS")

    # --- Compliance (fail-closed in production, see the model validator) -------------------------------
    compliance_mode_enabled: bool = Field(default=True, validation_alias="COMPLIANCE_MODE_ENABLED")
    audit_trail_enabled: bool = Field(default=True, validation_alias="AUDIT_TRAIL_ENABLED")
    require_recommendation_approval: bool = Field(default=True, validation_alias="REQUIRE_RECOMMENDATION_APPROVAL")

    # --- Logging -----------------------------------------------------------------------------------------
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")

    # ------------------------------------------------------------------------------------------------------
    @field_validator("cors_origins", "enabled_recommendation_types", mode="before")
    @classmethod
    def _parse_csv_lists(cls, value: Union[str, List[str]]) -> List[str]:
        return _csv_list(value)

    @field_validator("pii_allowed_categories", mode="before")
    @classmethod
    def _parse_allowed_categories(cls, value: Union[str, List[str], None]) -> List[str]:
        categories = [item.lower() for item in _csv_list(value)]
        unknown = sorted(set(categories) - ALLOWABLE_CATEGORIES)
        if unknown:
            raise ValueError(
                "PII_ALLOWED_CATEGORIES may only list low-sensitivity categories "
                f"({', '.join(sorted(ALLOWABLE_CATEGORIES))}); {len(unknown)} other value(s) were rejected"
            )
        return categories

    @field_validator("speech_endpoint")
    @classmethod
    def _check_speech_endpoint(cls, value: Optional[str]) -> Optional[str]:
        return _custom_domain_endpoint(value, "SPEECH_ENDPOINT")

    @field_validator("language_endpoint")
    @classmethod
    def _check_language_endpoint(cls, value: Optional[str]) -> Optional[str]:
        return _custom_domain_endpoint(value, "LANGUAGE_ENDPOINT")

    @property
    def is_local_development(self) -> bool:
        """True only for the explicit local-dev combination (``OBS_ENVIRONMENT=local`` + a dev ``ENVIRONMENT``)."""
        return (
            self.obs_environment.strip().lower() == "local"
            and self.environment.strip().lower() in _DEV_ENVIRONMENTS
        )

    @property
    def is_production_like(self) -> bool:
        """Anything that is not explicitly local development is treated as production."""
        return not self.is_local_development

    @model_validator(mode="after")
    def _enforce_production_guards(self) -> "Settings":
        """Refuse to start a production-like process with the compliance gates, or a dev aid, switched off."""
        if self.is_production_like:
            problems = []
            if not self.compliance_mode_enabled:
                problems.append("COMPLIANCE_MODE_ENABLED must be true")
            if not self.require_recommendation_approval:
                problems.append("REQUIRE_RECOMMENDATION_APPROVAL must be true")
            if self.pii_allow_local_dev_fallback:
                problems.append("PII_ALLOW_LOCAL_DEV_FALLBACK must be false (managed PII redaction is mandatory)")
            if self.allow_dev_sample_user:
                problems.append("ALLOW_DEV_SAMPLE_USER must be false")
            if problems:
                raise ValueError(
                    "Production-like configuration refused: " + "; ".join(problems)
                    + " (explicit local development needs OBS_ENVIRONMENT=local and ENVIRONMENT=development)"
                )
        return self

    # ------------------------------------------------------------------------------------------------------
    @property
    def via_apim(self) -> bool:
        """True when model traffic must go through the APIM AI gateway."""
        return bool((self.apim_gateway_url or "").strip())

    @property
    def approval_required(self) -> bool:
        """Compliance mode forces recommendation approval on (stricter wins)."""
        return bool(self.require_recommendation_approval or self.compliance_mode_enabled)

    def resolved_apim_audience_scope(self) -> str:
        """The gateway token scope (``<app-id>/.default``); raises when neither scope nor audience is set."""
        from accelerator_common.foundry.client_factory import resolve_apim_audience_scope

        return resolve_apim_audience_scope(self.apim_audience_scope, self.apim_gateway_audience)

    def model_env(self) -> Dict[str, str]:
        """Role -> alias mapping for ``ModelAliasResolver`` (so ``.env`` values are honoured too)."""
        return {
            "MODEL_PLANNER": self.model_planner,
            "MODEL_SPECIALIST": self.model_specialist,
            "MODEL_SYNTHESIZER": self.model_synthesizer,
            "MODEL_FAST": self.model_fast,
            "MODEL_ROUTER": self.model_router,
        }


_settings_instance: Optional[Settings] = None


def get_settings() -> Settings:
    """Get or create the settings singleton instance."""
    global _settings_instance
    if _settings_instance is None:
        _settings_instance = Settings()
    return _settings_instance


__all__ = ["Settings", "get_settings"]
