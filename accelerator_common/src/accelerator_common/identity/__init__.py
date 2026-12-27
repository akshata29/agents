"""Keyless identity: credential factory and Entra JWT validation."""

from accelerator_common.identity.credentials import (
    SCOPE_AI_FOUNDRY,
    SCOPE_COGNITIVE_SERVICES,
    SCOPE_COSMOS,
    KeylessCredentialRequired,
    build_async_credential,
    build_credential,
    build_token_provider,
    detect_secret_env,
    require_keyless_credential,
)
from accelerator_common.identity.easy_auth import (
    ASSURANCE_UNVERIFIED_DEV,
    ASSURANCE_VALIDATED,
    AuthenticationError,
    EasyAuthConfig,
    Principal,
    authenticate_headers,
    build_jwks_client,
    sample_user,
    sample_user_allowed,
    validate_bearer_token,
)

__all__ = [
    "ASSURANCE_UNVERIFIED_DEV",
    "ASSURANCE_VALIDATED",
    "SCOPE_AI_FOUNDRY",
    "SCOPE_COGNITIVE_SERVICES",
    "SCOPE_COSMOS",
    "AuthenticationError",
    "EasyAuthConfig",
    "KeylessCredentialRequired",
    "Principal",
    "authenticate_headers",
    "build_async_credential",
    "build_credential",
    "build_jwks_client",
    "build_token_provider",
    "detect_secret_env",
    "require_keyless_credential",
    "sample_user",
    "sample_user_allowed",
    "validate_bearer_token",
]
