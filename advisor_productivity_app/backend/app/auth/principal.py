"""Request authentication and resource-ownership guards for the Advisor Productivity backend (P02-T04).

This module replaces the former ``auth_guard`` (which trusted the spoofable ``X-MS-CLIENT-PRINCIPAL-ID`` header
and offered a ``local-dev-user`` fallback). Identity is validated once, by the shared
``accelerator_common.identity`` module:

* ``current_principal`` is a FastAPI dependency for **HTTP and WebSocket** routes: an Entra bearer token is
  validated against the tenant JWKS (issuer, audience, optional app-id allow-list). ``x-ms-client-principal*``
  headers are **never** trusted. The platform's ``x-ms-token-aad-access-token`` header is accepted only as a
  source of the bearer token, which the shared validator then verifies like any other token.
* The development sample user is the shared module's decision (``ENVIRONMENT=development`` +
  ``ALLOW_DEV_SAMPLE_USER=true``). This module adds no identity fallback of its own: no token and no sample user
  means ``401`` (HTTP) or a ``1008`` policy-violation close before the handshake is accepted (WebSocket).
* ``require_user`` returns only the caller's stored-owner id (the Entra object id). The id is derived from the
  validated token, never from a request body, query string or client-supplied header.
* ``assert_owner`` is the one ownership rule: ``404`` when the resource does not exist, ``403`` when it belongs
  to someone else. Ownership is a property of the *stored* resource.

Browsers cannot set an ``Authorization`` header on a WebSocket. In the deployed topology the Container Apps
EasyAuth sidecar authenticates the upgrade request from the session cookie and forwards the access token in
``x-ms-token-aad-access-token`` (requires the EasyAuth token store and an access token whose audience is in
``AUTH_AUDIENCES``); this module consumes exactly that header and nothing else.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Dict, Mapping, Optional, Tuple

from fastapi import HTTPException, WebSocketException
from starlette.requests import HTTPConnection

from accelerator_common.identity.easy_auth import (
    AuthenticationError,
    EasyAuthConfig,
    Principal,
    authenticate_headers,
    build_jwks_client,
)

WS_POLICY_VIOLATION = 1008


@lru_cache(maxsize=1)
def _auth_components() -> Tuple[Optional[EasyAuthConfig], Optional[Any]]:
    """Resolve the shared auth config/JWKS once; ``(None, None)`` when authentication is not configured."""
    try:
        config = EasyAuthConfig.from_env()
    except AuthenticationError:
        return None, None
    return config, build_jwks_client(config)


def _auth_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Normalise headers (lower-case keys) and surface the platform access token as a bearer token."""
    normalized = {str(key).lower(): value for key, value in headers.items()}
    if "authorization" not in normalized:
        token = normalized.get("x-ms-token-aad-access-token")
        if token:
            return {"authorization": f"Bearer {token}"}
    return normalized


def authenticate_request_headers(headers: Mapping[str, str]) -> Principal:
    """Validate request/handshake headers and return the principal, or raise ``HTTPException(401)``.

    The error detail carries only the shared module's stable reason code (for example
    ``missing_bearer_token``), never token or claim content.
    """
    config, jwks = _auth_components()
    try:
        return authenticate_headers(_auth_headers(headers), config=config, jwks=jwks)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=401,
            detail=f"Authentication required ({exc.reason})",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


async def current_principal(connection: HTTPConnection) -> Principal:
    """FastAPI dependency (HTTP and WebSocket): the validated caller, or fail closed.

    HTTP -> ``401``; WebSocket -> close code ``1008`` (policy violation) before the handshake is accepted.
    """
    try:
        return authenticate_request_headers(connection.headers)
    except HTTPException as exc:
        if connection.scope.get("type") == "websocket":
            raise WebSocketException(code=WS_POLICY_VIOLATION, reason="Authentication required") from exc
        raise


def principal_user_id(principal: Any) -> str:
    """The stored-owner identifier for a principal (its Entra object id)."""
    if isinstance(principal, str):
        return principal
    return str(principal.oid)


async def require_user(connection: HTTPConnection) -> str:
    """FastAPI dependency (HTTP and WebSocket): the authenticated caller's stored-owner id, or fail closed."""
    return principal_user_id(await current_principal(connection))


def _owner_of(resource: Any) -> Optional[str]:
    if isinstance(resource, Mapping):
        owner = resource.get("user_id")
    else:
        owner = getattr(resource, "user_id", None)
    return str(owner) if owner else None


def assert_owner(resource: Any, principal: Any, *, what: str = "Resource") -> Any:
    """Return ``resource`` when it exists and is owned by the caller; otherwise 404 (missing) / 403 (not owner)."""
    if resource is None:
        raise HTTPException(status_code=404, detail=f"{what} not found")
    owner = _owner_of(resource)
    if not owner or owner != principal_user_id(principal):
        raise HTTPException(status_code=403, detail="Access denied")
    return resource


__all__ = [
    "WS_POLICY_VIOLATION",
    "assert_owner",
    "authenticate_request_headers",
    "current_principal",
    "principal_user_id",
    "require_user",
]
