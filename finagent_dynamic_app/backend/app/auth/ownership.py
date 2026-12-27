"""Authenticated-caller and plan/step ownership guards for the legacy web API.

``require_user_id`` is a FastAPI dependency that fails closed (401) when no
authenticated principal is present. ``assert_plan_owner`` / ``assert_step_owner``
ensure the caller owns the plan/step before an approval, rejection or cancel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional
from typing import Mapping

from fastapi import HTTPException, Request

from accelerator_common.identity.easy_auth import (
    AuthenticationError,
    EasyAuthConfig,
    authenticate_headers,
    build_jwks_client,
)
from accelerator_common.hitl.approvals import ApprovalActor

from ..infra.settings import load_auth_environment


@lru_cache(maxsize=8)
def _jwks_for(config: EasyAuthConfig) -> Any:
    return build_jwks_client(config)


def get_authenticated_user_details(request_headers: Mapping[str, str]) -> dict[str, Any]:
    """Translate a shared, validated Entra principal to the existing route payload."""
    headers = {key.lower(): value for key, value in request_headers.items()}
    # EasyAuth forwards the access token for cookie-authenticated requests. It is still
    # cryptographically validated below; principal-id headers never establish identity.
    if "authorization" not in headers and headers.get("x-ms-token-aad-access-token"):
        headers["authorization"] = f"Bearer {headers['x-ms-token-aad-access-token']}"
    try:
        config = EasyAuthConfig.from_env(load_auth_environment())
    except AuthenticationError:
        config = None

    try:
        principal = authenticate_headers(
            headers,
            config=config,
            jwks=_jwks_for(config) if config is not None else None,
        )
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail="User authentication required") from exc

    if principal.assertion and (principal.principal_type != "user" or not principal.scopes):
        raise HTTPException(status_code=401, detail="Delegated user authentication required")

    return {
        "user_principal_id": principal.oid,
        "user_name": principal.upn,
        "auth_provider": "entra" if principal.assertion else "development",
        "auth_token": principal.assertion,
        "client_principal_b64": None,
        "aad_id_token": principal.assertion,
        "tenant_id": principal.tid,
        "identity_assurance": principal.identity_assurance,
        "token_claims_sha256": principal.token_claims_sha256,
    }


async def require_user_id(request: Request) -> str:
    """FastAPI dependency returning the authenticated caller's user id (401 if absent)."""
    details = get_authenticated_user_details(request_headers=request.headers)
    user_id = details.get("user_principal_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="User authentication required")
    return str(user_id)


@dataclass(frozen=True)
class ApprovalContext:
    """Request-local verified identity; the assertion is never persisted."""

    actor: ApprovalActor
    assertion: Optional[str] = field(default=None, repr=False, compare=False)


async def require_approval_context(request: Request) -> ApprovalContext:
    """Derive an actor and ephemeral assertion from the verified delegated token."""
    details = get_authenticated_user_details(request.headers)
    if details["identity_assurance"] != "entra_jwt_validated":
        raise HTTPException(status_code=401, detail="A validated delegated user token is required")
    return ApprovalContext(
        actor=ApprovalActor(
            oid=details["user_principal_id"],
            tenant_id=details["tenant_id"],
            upn=details["user_name"],
            identity_assurance="backend_validated_jwt",
            token_claims_sha256=details["token_claims_sha256"],
        ),
        assertion=details["auth_token"],
    )


async def require_approval_actor(request: Request) -> ApprovalActor:
    return (await require_approval_context(request)).actor


def _owner_matches(resource: Any, user_id: str) -> bool:
    owner = getattr(resource, "user_id", None)
    return bool(owner) and str(owner) == str(user_id)


async def assert_plan_owner(cosmos: Any, plan_id: str, session_id: Optional[str], user_id: str) -> Any:
    """Return the plan if it exists and is owned by ``user_id``; else 404/403."""
    plan = await cosmos.get_plan(plan_id, session_id) if session_id else await cosmos.get_plan(plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    if not _owner_matches(plan, user_id):
        raise HTTPException(status_code=403, detail="Caller does not own this plan")
    if session_id and getattr(plan, "session_id", session_id) != session_id:
        raise HTTPException(status_code=403, detail="Plan does not belong to this session")
    return plan


async def assert_session_owner(
    cosmos: Any, session_id: str, user_id: str, *, allow_missing: bool = False
) -> Any:
    """Return the session (or its plan) if every stored record is owned by ``user_id``.

    Raises 404 when nothing exists for ``session_id`` (unless ``allow_missing``) and 403
    when any session or plan record for it belongs to another user.
    """
    session = await cosmos.get_session(session_id)
    plan = await cosmos.get_plan_by_session(session_id)
    plans = list(plan) if isinstance(plan, (list, tuple)) else ([plan] if plan else [])
    records = ([session] if session else []) + plans
    if not records:
        if allow_missing:
            return None
        raise HTTPException(status_code=404, detail="Session not found")
    for record in records:
        if not _owner_matches(record, user_id):
            raise HTTPException(status_code=403, detail="Caller does not own this session")
    return records[0]


async def assert_step_owner(
    cosmos: Any, plan_id: str, session_id: str, step_id: Optional[str], user_id: str
) -> Any:
    """Verify the caller owns the plan and (when given) the step belongs to that plan."""
    plan = await assert_plan_owner(cosmos, plan_id, session_id, user_id)
    if step_id:
        step = await cosmos.get_step(step_id, session_id)
        if not step or getattr(step, "plan_id", None) != plan_id:
            raise HTTPException(status_code=404, detail="Step not found")
        if not _owner_matches(step, user_id):
            raise HTTPException(status_code=403, detail="Caller does not own this step")
    return plan
