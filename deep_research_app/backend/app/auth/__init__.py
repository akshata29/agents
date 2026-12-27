"""Authentication package for the Deep Research application (shared Entra/Easy Auth validation)."""

from .principal import (
    assert_owner,
    authenticate_request_headers,
    current_principal,
    principal_user_id,
)

__all__ = [
    "assert_owner",
    "authenticate_request_headers",
    "current_principal",
    "principal_user_id",
]
