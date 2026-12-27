"""Deep Research settings: keyless, explicit and deployment-compatible (P02-T03).

There is deliberately **no API-key and no client-secret setting** for any Azure service. Model calls go
through the shared ``FoundryRuntimeFactory`` (Entra token -> APIM AI gateway), and Cosmos DB, Blob Storage
and Document Intelligence use the shared keyless credential. A leaked key variable is therefore ignored
(``extra="ignore"``) instead of being parsed.

The only secret this app can receive is the optional ``TAVILY_API_KEY`` web-search key. In a deployment it is
a Key Vault secret reference injected as an environment variable; it must never be committed or defaulted.

Cosmos topology (explicit, never guessed):

* **State (read + write):** ``DEEP_RESEARCH_STATE_DATABASE`` / ``DEEP_RESEARCH_STATE_CONTAINER``. The defaults
  are the deployed Caldova resources (database ``accelerator_state``, container ``deep_research_sessions``,
  partition key ``/session_id``). The app never creates a container.
* **Legacy (read-only, optional):** ``COSMOS_DB_DATABASE`` / ``COSMOS_DB_CONTAINER`` are the *old* Deep
  Research variables. They are never written to. When both are set the repository dual-reads old
  ``session`` / ``research_run`` documents; when either is missing there is no legacy read.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Union

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed, keyless configuration surface for the Deep Research backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    # --- Foundry / APIM AI gateway (model access is keyless Entra) -------------------------------------
    foundry_project_endpoint: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_AI_PROJECT_ENDPOINT", "FOUNDRY_PROJECT_ENDPOINT"),
    )
    apim_gateway_url: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_URL")
    # Entra v2 scope for the gateway app: "<gateway-app-id>/.default" (or an audience to derive it from).
    apim_audience_scope: Optional[str] = Field(default=None, validation_alias="APIM_AUDIENCE_SCOPE")
    apim_gateway_audience: Optional[str] = Field(default=None, validation_alias="APIM_GATEWAY_AUDIENCE")

    # Reasoning-class model roles. Defaults are the Caldova GA aliases; override per environment.
    model_planner: str = Field(default="gpt-5.4", validation_alias="MODEL_PLANNER")
    model_specialist: str = Field(default="gpt-5.4", validation_alias="MODEL_SPECIALIST")
    model_synthesizer: str = Field(default="gpt-5.6-sol", validation_alias="MODEL_SYNTHESIZER")
    model_fast: str = Field(default="gpt-5.4-mini", validation_alias="MODEL_FAST")
    model_router: str = Field(default="model-router", validation_alias="MODEL_ROUTER")

    # --- Identity (user-assigned managed identity client id; no secret) ---------------------------------
    azure_tenant_id: Optional[str] = Field(default=None, validation_alias="AZURE_TENANT_ID")
    azure_client_id: Optional[str] = Field(default=None, validation_alias="AZURE_CLIENT_ID")

    # --- Document storage + extraction (keyless) ---------------------------------------------------------
    azure_blob_storage_name: Optional[str] = Field(default=None, validation_alias="AZURE_BLOB_STORAGE_NAME")
    azure_storage_container: str = Field(default="research-documents", validation_alias="AZURE_STORAGE_CONTAINER")
    azure_document_intelligence_endpoint: Optional[str] = Field(
        default=None, validation_alias="AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT"
    )

    # --- Optional real web fallback (Key Vault secret reference at deployment) ---------------------------
    tavily_api_key: Optional[str] = Field(default=None, validation_alias="TAVILY_API_KEY")

    # --- Cosmos DB (keyless; see module docstring for the topology) --------------------------------------
    cosmos_endpoint: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("COSMOSDB_ENDPOINT", "COSMOS_ENDPOINT")
    )
    state_database: str = Field(default="accelerator_state", validation_alias="DEEP_RESEARCH_STATE_DATABASE")
    state_container: str = Field(default="deep_research_sessions", validation_alias="DEEP_RESEARCH_STATE_CONTAINER")
    legacy_database: Optional[str] = Field(default=None, validation_alias="COSMOS_DB_DATABASE")
    legacy_container: Optional[str] = Field(default=None, validation_alias="COSMOS_DB_CONTAINER")

    # --- HTTP ---------------------------------------------------------------------------------------------
    cors_origins: Union[str, List[str], None] = Field(default=None, validation_alias="CORS_ORIGINS")

    # ------------------------------------------------------------------------------------------------------
    @property
    def via_apim(self) -> bool:
        """True when model traffic must go through the APIM AI gateway."""
        return bool((self.apim_gateway_url or "").strip())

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

    @property
    def legacy_cosmos_configured(self) -> bool:
        """True only when an explicit legacy location differs from the state location."""
        database = (self.legacy_database or "").strip()
        container = (self.legacy_container or "").strip()
        if not database or not container:
            return False
        return (database, container) != (self.state_database, self.state_container)


__all__ = ["Settings"]
