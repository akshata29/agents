"""Foundry runtime: model roles/aliases and client factory."""

from accelerator_common.foundry.client_factory import (
    GATEWAY_OPENAI_PATH,
    AgentVersionCache,
    EnsureResult,
    FoundryRuntimeFactory,
    build_apim_openai_client,
    build_async_project_client,
    build_gateway_token_provider,
    build_project_client,
    definition_hash,
    ensure_versioned_agent,
    ensure_versioned_agent_async,
    normalize_gateway_openai_url,
    resolve_apim_audience_scope,
)
from accelerator_common.foundry.models import (
    DEFAULT_ALIASES,
    RUNTIME_ROLES,
    ModelAliasResolver,
    ModelRole,
    build_model_params,
    is_reasoning_model,
    validate_foundry_iq_planner_model,
)

__all__ = [
    "DEFAULT_ALIASES",
    "GATEWAY_OPENAI_PATH",
    "RUNTIME_ROLES",
    "AgentVersionCache",
    "EnsureResult",
    "FoundryRuntimeFactory",
    "ModelAliasResolver",
    "ModelRole",
    "build_apim_openai_client",
    "build_async_project_client",
    "build_gateway_token_provider",
    "build_model_params",
    "build_project_client",
    "definition_hash",
    "ensure_versioned_agent",
    "ensure_versioned_agent_async",
    "is_reasoning_model",
    "normalize_gateway_openai_url",
    "resolve_apim_audience_scope",
    "validate_foundry_iq_planner_model",
]
