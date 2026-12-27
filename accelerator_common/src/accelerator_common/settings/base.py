"""Typed base settings shared by every accelerator app (P01-T02).

Only configuration that is common to all apps lives here; app-specific settings stay in the
app. No field accepts an API key or client secret: authentication is keyless (see
:mod:`accelerator_common.identity.credentials`).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from accelerator_common.settings.feature_flags import FeatureFlags, load_feature_flags


class AcceleratorSettings(BaseSettings):
    """Common process settings. Environment variables only (the app loads ``.env`` itself)."""

    model_config = SettingsConfigDict(case_sensitive=False, extra="ignore", populate_by_name=True)

    accel_profile: str = Field(default="production", validation_alias="ACCEL_PROFILE")
    environment: str = Field(default="production", validation_alias="ENVIRONMENT")
    obs_environment: str = Field(default="production", validation_alias="OBS_ENVIRONMENT")

    # Identity (keyless). ``AZURE_CLIENT_ID`` selects a user-assigned managed identity.
    azure_client_id: Optional[str] = Field(default=None, validation_alias="AZURE_CLIENT_ID")
    azure_tenant_id: Optional[str] = Field(default=None, validation_alias="AZURE_TENANT_ID")

    foundry_project_endpoint: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_AI_PROJECT_ENDPOINT", "FOUNDRY_PROJECT_ENDPOINT"),
    )
    apim_gateway_url: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_URL")
    # Entra v2 scope of the gateway app registration (``<app-id>/.default``) or its audience
    # (``api://<app-id>``); one of the two is required whenever ``APIM_GATEWAY_URL`` is set.
    apim_audience_scope: Optional[str] = Field(default=None, validation_alias="APIM_AUDIENCE_SCOPE")
    apim_gateway_audience: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_AUDIENCE")

    cosmos_endpoint: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("COSMOSDB_ENDPOINT", "COSMOS_ENDPOINT")
    )
    cosmos_database: str = Field(default="finagent", validation_alias=AliasChoices("COSMOSDB_DATABASE", "COSMOS_DATABASE"))

    @property
    def is_local(self) -> bool:
        return self.obs_environment.strip().lower() == "local"

    @property
    def is_development(self) -> bool:
        return self.environment.strip().lower() == "development"

    def flags(self) -> FeatureFlags:
        """Effective feature flags for the current process environment."""
        return load_feature_flags()


@lru_cache(maxsize=1)
def get_settings() -> AcceleratorSettings:
    """Process-wide settings singleton (call ``get_settings.cache_clear()`` in tests)."""
    return AcceleratorSettings()
