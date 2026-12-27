"""Authentication and ownership guards for the Advisor Productivity backend (shared JWT identity)."""

from .principal import (
    WS_POLICY_VIOLATION,
    assert_owner,
    authenticate_request_headers,
    current_principal,
    principal_user_id,
    require_user,
)

__all__ = [
    "WS_POLICY_VIOLATION",
    "assert_owner",
    "authenticate_request_headers",
    "current_principal",
    "principal_user_id",
    "require_user",
]
