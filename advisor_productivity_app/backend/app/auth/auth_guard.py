"""Authentication guard for the advisor productivity backend (REST + WebSocket).

Fail-closed: a request is accepted only when an authenticated principal is present
(Azure Container Apps / App Service EasyAuth ``X-MS-CLIENT-PRINCIPAL-ID``), unless BOTH
``ENVIRONMENT`` is ``local``/``development``/``test`` AND ``ALLOW_DEV_SAMPLE_USER=true``.

This module is intentionally dependency-light (FastAPI/Starlette only, no ``app.*`` imports)
so it can be unit-tested in isolation.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

from fastapi import HTTPException, WebSocketException
from starlette.requests import HTTPConnection

PRINCIPAL_HEADER = "x-ms-client-principal-id"
DEV_SAMPLE_USER_ID = "local-dev-user"
_DEV_ENVIRONMENTS = frozenset({"local", "development", "test"})
WS_POLICY_VIOLATION = 1008


def dev_sample_user_allowed() -> bool:
    """True only when ENVIRONMENT is local/development/test AND ALLOW_DEV_SAMPLE_USER=true."""
    environment = os.getenv("ENVIRONMENT", "").strip().lower()
    allow = os.getenv("ALLOW_DEV_SAMPLE_USER", "").strip().lower()
    return environment in _DEV_ENVIRONMENTS and allow == "true"


def resolve_user_id(headers: Mapping[str, str]) -> Optional[str]:
    """Return the authenticated user id from headers, the dev sample user, or None."""
    lowered = {str(k).lower(): v for k, v in headers.items()}
    principal = (lowered.get(PRINCIPAL_HEADER) or "").strip()
    if principal:
        return principal
    if dev_sample_user_allowed():
        return DEV_SAMPLE_USER_ID
    return None


async def require_user(connection: HTTPConnection) -> str:
    """FastAPI dependency (HTTP and WebSocket): returns the user id or fails closed.

    HTTP -> ``401``; WebSocket -> close code ``1008`` (policy violation) before accept.
    """
    user_id = resolve_user_id(connection.headers)
    if user_id:
        return user_id
    if connection.scope.get("type") == "websocket":
        raise WebSocketException(code=WS_POLICY_VIOLATION, reason="Authentication required")
    raise HTTPException(status_code=401, detail="Authentication required")
