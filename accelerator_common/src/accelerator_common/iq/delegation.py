"""User-bound delegation while treating downstream access tokens as opaque."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any

import jwt
from pydantic import SecretStr

from accelerator_common.identity.easy_auth import (
    AuthenticationError,
    EasyAuthConfig,
    build_jwks_client,
    validate_bearer_token,
)

from .interfaces import IQCallContext, IQDenied, IQUnavailable, RunMode
from .native_cache import NativePublicClientCache, NativeTokenProof, NativeUserSession

logger = logging.getLogger(__name__)
_NATIVE_INTERACTIVE_TIMEOUT_SECONDS = 600
_NATIVE_HTTP_TIMEOUT_SECONDS = 30
_SAFE_OAUTH_ERRORS = frozenset({
    "access_denied", "consent_required", "interaction_required", "invalid_client", "invalid_grant",
    "invalid_request", "invalid_scope", "login_required", "server_error", "temporarily_unavailable",
    "unauthorized_client",
})
_INTERACTIVE_REQUIRED_ERRORS = frozenset({"consent_required", "interaction_required", "invalid_grant", "login_required"})


def _native_failure(phase: str, category: str, started: float, *, detail: str = "none") -> None:
    logger.warning(
        "iq.delegation.interactive_failed phase=%s category=%s detail=%s elapsed_ms=%d",
        phase, category, detail, max(0, round((time.monotonic() - started) * 1000)),
    )


@dataclass(frozen=True)
class _Resource:
    authority: str
    obo_scope: str
    interactive_scopes: tuple[str, ...]
    required_scopes: frozenset[str]


_RESOURCES = {
    "work": _Resource(
        "api://workiq.svc.cloud.microsoft",
        "api://workiq.svc.cloud.microsoft/WorkIQ.Read",
        ("api://workiq.svc.cloud.microsoft/WorkIQ.Read",),
        frozenset({"WorkIQ.Read"}),
    ),
    "work_retrieval": _Resource(
        "api://workiq.svc.cloud.microsoft",
        "api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask",
        ("api://workiq.svc.cloud.microsoft/WorkIQAgent.Ask",),
        frozenset({"WorkIQAgent.Ask"}),
    ),
    "m365_retrieval": _Resource(
        "https://graph.microsoft.com",
        "https://graph.microsoft.com/.default",
        ("https://graph.microsoft.com/Files.Read.All", "https://graph.microsoft.com/Sites.Read.All"),
        frozenset({"Files.Read.All", "Sites.Read.All"}),
    ),
    "fabric": _Resource(
        "https://api.fabric.microsoft.com",
        "https://api.fabric.microsoft.com/.default",
        ("https://api.fabric.microsoft.com/.default",),
        frozenset({"DataAgent.Execute.All"}),
    ),
}
_OIDC_SCOPES = frozenset({"openid", "profile", "offline_access", "email"})


@dataclass(frozen=True, eq=False)
class DelegatedAccessToken:
    """Request-bound native SDK result; the opaque bearer is never represented."""

    expires_on: float
    resource: str
    authority: str
    scope_metadata: tuple[str, ...]
    _token: SecretStr = field(repr=False)
    _issuer: object = field(repr=False, compare=False)
    _binding: bytes = field(repr=False, compare=False)
    _native_session: NativeUserSession | None = field(default=None, repr=False, compare=False)
    _native_generation: int | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, repr=False)
class _ValidatedExchange:
    token: str
    expires_on: float
    token_expires_on: float
    scopes: tuple[str, ...]
    native_generation: int | None = None


@dataclass(repr=False)
class _NativeAttempt:
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    session: NativeUserSession | None = None
    used_session: bool = False
    phase: str = "sdk_setup"


class _NativeAttemptCancelled(Exception):
    pass


def _context_binding(ctx: IQCallContext) -> bytes:
    if not ctx.user_assertion or not ctx.principal_oid or ctx.run_mode != RunMode.INTERACTIVE:
        raise IQDenied("denied_mode", "interactive_delegation_required")
    digest = hashlib.sha256()
    for value in (
        ctx.tenant_id.lower(), ctx.principal_oid.lower(), ctx.session_id, ctx.run_id,
        ctx.run_mode.value, ctx.user_assertion.get_secret_value(),
    ):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.digest()


def _scope_metadata(result: dict[str, Any], resource: _Resource, requested: tuple[str, ...]) -> tuple[str, ...]:
    raw = result.get("scope")
    if isinstance(raw, str):
        scopes = raw.split()
    elif isinstance(raw, (list, tuple)) and all(isinstance(item, str) for item in raw):
        scopes = list(raw)
    else:
        raise IQDenied("denied_acl", "delegated_scope_metadata_missing")
    if not scopes or any(not item or item.strip() != item or any(char.isspace() for char in item) for item in scopes):
        raise IQDenied("denied_acl", "delegated_scope_metadata_invalid")

    services: set[str] = set()
    default_requested = any(scope == f"{resource.authority}/.default" for scope in requested)
    for scope in scopes:
        if scope in _OIDC_SCOPES:
            continue
        prefix = f"{resource.authority}/"
        if scope.startswith(prefix):
            name = scope[len(prefix):]
            if resource.authority == "https://graph.microsoft.com" and name in _OIDC_SCOPES:
                continue
        elif "/" not in scope and ":" not in scope:
            name = scope
        else:
            raise IQDenied("denied_acl", "delegated_scope_resource_mismatch")
        if name == ".default" and default_requested:
            continue
        if name not in resource.required_scopes:
            raise IQDenied("denied_acl", "delegated_scope_not_approved")
        services.add(name)
    if services != resource.required_scopes:
        raise IQDenied("denied_acl", "delegated_scope_missing")
    return tuple(scopes)


class DelegatedTokenBroker:
    """Acquire user-bound native tokens without inspecting resource-owned tokens."""

    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        inbound_audiences: tuple[str, ...],
        inbound_allowed_app_ids: tuple[str, ...] = (),
        inbound_required_scopes: tuple[str, ...] = ("access_as_user",),
        managed_identity_client_id: str | None = None,
        allow_work_retrieval: bool = False,
        allow_m365_retrieval: bool = False,
        local_public_client: bool = False,
        native_public_client_cache: NativePublicClientCache | None = None,
        jwks: Any = None,
    ) -> None:
        allowed_audiences = {client_id.lower(), f"api://{client_id}".lower()} if isinstance(client_id, str) else set()
        if (
            not tenant_id
            or not client_id
            or not inbound_audiences
            or any(not isinstance(audience, str) or audience.lower() not in allowed_audiences
                   for audience in inbound_audiences)
            or "access_as_user" not in inbound_required_scopes
        ):
            raise ValueError("OBO requires a tenant, application and inbound audience")
        self._tenant_id = tenant_id
        self._client_id = client_id
        self._managed_identity_client_id = managed_identity_client_id
        self._allow_work_retrieval = allow_work_retrieval
        self._allow_m365_retrieval = allow_m365_retrieval
        self._local_public_client = local_public_client
        self._native_public_client_cache = native_public_client_cache
        self._inbound_required_scopes = inbound_required_scopes
        self._inbound = EasyAuthConfig(
            tenant_id=tenant_id, audiences=inbound_audiences, allowed_app_ids=inbound_allowed_app_ids
        )
        self._jwks = jwks or build_jwks_client(self._inbound)
        self._issuer = object()
        self._issued: weakref.WeakSet[DelegatedAccessToken] = weakref.WeakSet()

    def _validate_inbound(self, assertion: str, ctx: IQCallContext) -> float:
        try:
            principal = validate_bearer_token(assertion, self._inbound, self._jwks)
            # This assertion is for our own API and was signature-validated above.
            expiry = jwt.decode(assertion, options={"verify_signature": False, "verify_aud": False}).get("exp")
        except (AuthenticationError, jwt.PyJWTError):
            raise IQDenied("denied_acl", "invalid_delegated_token") from None
        if (
            principal.principal_type != "user"
            or not principal.scopes
            or not ctx.principal_oid
            or principal.oid.lower() != ctx.principal_oid.lower()
            or principal.tid.lower() != ctx.tenant_id.lower()
            or ctx.tenant_id.lower() != self._tenant_id.lower()
            or not set(self._inbound_required_scopes) <= set(principal.scopes)
            or isinstance(expiry, bool)
            or not isinstance(expiry, (int, float))
            or not math.isfinite(expiry)
            or expiry <= time.time() + 30
        ):
            raise IQDenied("denied_acl", "delegated_identity_or_scope_mismatch")
        return float(expiry)

    def _validate_native_account(
        self, result: dict[str, Any], ctx: IQCallContext, *, require_nonce: bool = True,
    ) -> float:
        id_token = result.get("id_token")
        sdk_claims = result.get("id_token_claims")
        if (
            not isinstance(id_token, str)
            or not id_token
            or not isinstance(sdk_claims, dict)
            or (require_nonce and (not isinstance(sdk_claims.get("nonce"), str) or not sdk_claims["nonce"]))
        ):
            raise IQDenied("denied_acl", "native_identity_unavailable")
        try:
            key = self._jwks.get_signing_key_from_jwt(id_token)
            claims = jwt.decode(
                id_token,
                key=getattr(key, "key", key),
                algorithms=["RS256"],
                audience=self._client_id,
                issuer=f"https://login.microsoftonline.com/{self._tenant_id}/v2.0",
                options={"require": ["exp", "iss", "aud", "tid", "oid", *(["nonce"] if require_nonce else [])]},
            )
        except Exception:
            raise IQDenied("denied_acl", "native_identity_invalid") from None
        if (
            not ctx.principal_oid
            or (require_nonce and claims.get("nonce") != sdk_claims["nonce"])
            or (not require_nonce and "nonce" in sdk_claims and claims.get("nonce") != sdk_claims["nonce"])
            or str(claims.get("oid", "")).lower() != ctx.principal_oid.lower()
            or str(claims.get("tid", "")).lower() != ctx.tenant_id.lower()
            or ctx.tenant_id.lower() != self._tenant_id.lower()
        ):
            raise IQDenied("denied_acl", "delegated_identity_or_scope_mismatch")
        expiry = claims.get("exp")
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry):
            raise IQDenied("denied_acl", "native_identity_invalid")
        return float(expiry)

    def _validated_exchange(
        self, result: Any, ctx: IQCallContext, spec: _Resource, requested: tuple[str, ...],
        started: float, assertion_expiry: float, started_monotonic: float, *,
        identity: dict[str, Any] | None = None, proof: NativeTokenProof | None = None,
    ) -> _ValidatedExchange:
        if (
            not isinstance(result, dict)
            or result.get("error")
            or not isinstance(result.get("access_token"), str)
            or not result["access_token"]
            or str(result.get("token_type", "")).lower() != "bearer"
        ):
            if self._local_public_client:
                error = result.get("error") if isinstance(result, dict) else None
                if error:
                    code = error if isinstance(error, str) and error in _SAFE_OAUTH_ERRORS else "other"
                    _native_failure("response", "oauth_error", started_monotonic, detail=code)
                else:
                    _native_failure("response", "malformed_response", started_monotonic)
            raise IQUnavailable("delegated_exchange_unavailable")
        lifetime = result.get("expires_in")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not math.isfinite(lifetime):
            raise IQDenied("denied_acl", "delegated_expiry_unavailable")
        token = result["access_token"]
        fingerprint = hashlib.sha256(token.encode("utf-8")).digest()
        token_expiry = started + float(lifetime)
        if proof and hmac.compare_digest(fingerprint, proof.fingerprint):
            token_expiry = min(token_expiry, proof.expires_on)
        expiry = min(token_expiry, assertion_expiry)
        if expiry <= time.time() + 30:
            raise IQDenied("denied_acl", "delegated_token_expired")
        if self._local_public_client:
            identity_expiry = self._validate_native_account(identity or result, ctx)
            if identity is not None and result.get("id_token"):
                identity_expiry = min(identity_expiry, self._validate_native_account(result, ctx, require_nonce=False))
            expiry = min(expiry, identity_expiry)
            if expiry <= time.time() + 30:
                raise IQDenied("denied_acl", "native_identity_expired")
        if result.get("scope") is None and proof and hmac.compare_digest(fingerprint, proof.fingerprint):
            scopes = proof.scopes
        else:
            scopes = _scope_metadata(result, spec, requested)
        return _ValidatedExchange(token=token, expires_on=expiry, token_expires_on=token_expiry, scopes=scopes)

    def _native_account(
        self, client: Any, ctx: IQCallContext, *, home_account_id: str | None = None,
    ) -> dict[str, Any] | None:
        accounts = client.get_accounts()
        if not isinstance(accounts, list):
            raise IQDenied("denied_acl", "native_account_unavailable")
        if not accounts:
            return None
        if len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise IQDenied("denied_acl", "native_account_mismatch")
        account = accounts[0]
        oid, tenant, home = account.get("local_account_id"), account.get("realm"), account.get("home_account_id")
        if (
            not isinstance(oid, str) or not ctx.principal_oid or oid.lower() != ctx.principal_oid.lower()
            or not isinstance(tenant, str) or tenant.lower() != ctx.tenant_id.lower()
            or not isinstance(home, str) or not home
            or (home_account_id is not None and home != home_account_id)
        ):
            raise IQDenied("denied_acl", "native_account_mismatch")
        return account

    def _cached_native_exchange(
        self, *, cache: NativePublicClientCache, key: tuple[str, str, str], attempt: _NativeAttempt,
        ctx: IQCallContext, spec: _Resource, resource: str, requested: tuple[str, ...], started: float,
        assertion_expiry: float, started_monotonic: float, msal: Any,
    ) -> _ValidatedExchange:
        session = cache.checkout(key)
        with attempt.lock:
            attempt.session = session
        try:
            with session.lock:
                def check_active() -> None:
                    if attempt.cancelled.is_set() or session.revoked.is_set():
                        raise _NativeAttemptCancelled()
                    if assertion_expiry <= time.time() + 30:
                        raise IQDenied("denied_acl", "delegated_token_expired")

                with attempt.lock:
                    check_active()
                    attempt.used_session = True
                try:
                    identity = None
                    account = None
                    if session.client and not (session.identity_token and session.nonce and session.home_account_id):
                        session.discard()
                    if session.client and session.identity_token and session.nonce:
                        if session.identity_expires_on <= time.time() + 30:
                            session.discard()
                        else:
                            identity = {
                                "id_token": session.identity_token.get_secret_value(),
                                "id_token_claims": {"nonce": session.nonce.get_secret_value()},
                            }
                            self._validate_native_account(identity, ctx)
                            attempt.phase = "account"
                            account = self._native_account(session.client, ctx, home_account_id=session.home_account_id)
                            check_active()
                            if account is None:
                                session.discard()
                                identity = None
                    if session.client is None:
                        attempt.phase = "client_initialization"
                        session.client = msal.PublicClientApplication(
                            self._client_id,
                            authority=f"https://login.microsoftonline.com/{self._tenant_id}",
                            token_cache=msal.TokenCache(),
                            http_cache={},
                            enable_pii_log=False,
                            timeout=_NATIVE_HTTP_TIMEOUT_SECONDS,
                        )
                        check_active()
                    client = session.client
                    result = None
                    if account is not None:
                        attempt.phase = "silent"
                        result = client.acquire_token_silent(scopes=list(requested), account=account)
                        check_active()
                        if result is None:
                            result = client.acquire_token_silent_with_error(scopes=list(requested), account=account)
                            check_active()
                            if result is None or (
                                isinstance(result, dict) and result.get("error") in _INTERACTIVE_REQUIRED_ERRORS
                            ):
                                result = None
                    interactive = result is None
                    if interactive:
                        check_active()
                        attempt.phase = "interactive"
                        result = client.acquire_token_interactive(
                            scopes=list(requested), prompt="select_account", timeout=_NATIVE_INTERACTIVE_TIMEOUT_SECONDS,
                        )
                        check_active()
                        identity = None
                    validated = self._validated_exchange(
                        result, ctx, spec, requested, started, assertion_expiry, started_monotonic,
                        identity=identity, proof=session.token_proofs.get(resource) if identity else None,
                    )
                    check_active()
                    selected = self._native_account(
                        client, ctx, home_account_id=session.home_account_id if identity else None,
                    )
                    if selected is None:
                        raise IQDenied("denied_acl", "native_account_unavailable")
                    if interactive:
                        identity_expiry = self._validate_native_account(result, ctx)
                        if identity_expiry <= time.time() + 30:
                            raise IQDenied("denied_acl", "native_identity_expired")
                        session.identity_token = SecretStr(result["id_token"])
                        session.nonce = SecretStr(result["id_token_claims"]["nonce"])
                        session.identity_expires_on = identity_expiry
                        session.home_account_id = selected["home_account_id"]
                        session.token_proofs.clear()
                    session.token_proofs[resource] = NativeTokenProof(
                        fingerprint=hashlib.sha256(validated.token.encode("utf-8")).digest(),
                        scopes=validated.scopes,
                        expires_on=validated.token_expires_on,
                    )
                    check_active()
                    return _ValidatedExchange(
                        token=validated.token, expires_on=validated.expires_on,
                        token_expires_on=validated.token_expires_on, scopes=validated.scopes,
                        native_generation=session.generation,
                    )
                except Exception:
                    cache.invalidate(key, session)
                    session.discard()
                    raise
        finally:
            cache.release(session)

    async def get_token(self, ctx: IQCallContext, resource: str) -> DelegatedAccessToken:
        if resource not in _RESOURCES:
            raise IQDenied("denied_acl", "unsupported_delegated_resource")
        if resource == "work_retrieval" and not self._allow_work_retrieval:
            raise IQDenied("denied_flag", "work_retrieval_approval_required")
        if resource == "m365_retrieval" and not self._allow_m365_retrieval:
            raise IQDenied("denied_flag", "m365_retrieval_consent_required")
        binding = _context_binding(ctx)
        assertion = ctx.user_assertion.get_secret_value()
        assertion_expiry = self._validate_inbound(assertion, ctx)
        spec = _RESOURCES[resource]
        requested = spec.interactive_scopes if self._local_public_client else (spec.obo_scope,)
        started = time.time()
        started_monotonic = time.monotonic()
        attempt = _NativeAttempt()
        cache = self._native_public_client_cache if self._local_public_client else None
        cache_key = (ctx.tenant_id.lower(), ctx.principal_oid.lower(), self._client_id.lower()) if cache else None

        def exchange() -> dict[str, Any] | _ValidatedExchange:
            phase = "sdk_setup"
            timeout_error: Any = None
            requests_timeout: Any = ()
            try:
                from accelerator_common.observability.logging import install_msal_token_response_filter

                install_msal_token_response_filter()
                import msal

                timeout_error = getattr(msal, "BrowserInteractionTimeoutError", None)
                if cache is not None and cache_key is not None:
                    from requests.exceptions import Timeout as RequestsTimeout

                    requests_timeout = RequestsTimeout
                    return self._cached_native_exchange(
                        cache=cache, key=cache_key, attempt=attempt, ctx=ctx, spec=spec, resource=resource,
                        requested=requested, started=started, assertion_expiry=assertion_expiry,
                        started_monotonic=started_monotonic, msal=msal,
                    )
                authority = f"https://login.microsoftonline.com/{self._tenant_id}"
                options = {
                    "authority": authority, "token_cache": msal.TokenCache(), "http_cache": {}, "enable_pii_log": False,
                }
                if self._local_public_client:
                    from requests.exceptions import Timeout as RequestsTimeout

                    requests_timeout = RequestsTimeout
                    phase = "client_initialization"
                    app = msal.PublicClientApplication(
                        self._client_id, timeout=_NATIVE_HTTP_TIMEOUT_SECONDS, **options,
                    )
                    phase = "interactive"
                    return app.acquire_token_interactive(
                        scopes=list(requested), prompt="select_account", timeout=_NATIVE_INTERACTIVE_TIMEOUT_SECONDS,
                    )
                from azure.identity import ManagedIdentityCredential

                managed = ManagedIdentityCredential(client_id=self._managed_identity_client_id)
                try:
                    app = msal.ConfidentialClientApplication(
                        self._client_id,
                        client_credential={
                            "client_assertion": lambda: managed.get_token("api://AzureADTokenExchange/.default").token
                        },
                        **options,
                    )
                    return app.acquire_token_on_behalf_of(user_assertion=assertion, scopes=list(requested))
                finally:
                    managed.close()
            except (IQDenied, IQUnavailable, _NativeAttemptCancelled):
                raise
            except Exception as exc:
                if self._local_public_client:
                    phase = attempt.phase if cache is not None else phase
                    if phase == "interactive" and isinstance(timeout_error, type) and isinstance(exc, timeout_error):
                        category, detail = "sdk_browser_timeout", "BrowserInteractionTimeoutError"
                    elif isinstance(exc, requests_timeout):
                        category, detail = "sdk_network_timeout", "RequestsTimeout"
                    elif type(exc) is TypeError:
                        category, detail = "sdk_type_error", "TypeError"
                    elif type(exc) is ValueError:
                        category, detail = "sdk_value_error", "ValueError"
                    elif type(exc) is TimeoutError:
                        category, detail = "sdk_timeout_error", "TimeoutError"
                    else:
                        category, detail = "sdk_exception", "OtherException"
                    _native_failure(phase, category, started_monotonic, detail=detail)
                raise

        try:
            result = await asyncio.to_thread(exchange)
        except asyncio.CancelledError:
            attempt.cancelled.set()
            with attempt.lock:
                session = attempt.session
                used_session = attempt.used_session
            if cache is not None and cache_key is not None and session is not None and used_session:
                cache.invalidate(cache_key, session)
            raise
        except (IQDenied, IQUnavailable):
            raise
        except _NativeAttemptCancelled:
            raise IQUnavailable("native_session_interrupted") from None
        except Exception:
            raise IQUnavailable("delegated_exchange_unavailable") from None
        if cache is not None and attempt.session is not None and attempt.session.revoked.is_set():
            raise IQUnavailable("native_session_interrupted")
        validated = result if isinstance(result, _ValidatedExchange) else self._validated_exchange(
            result, ctx, spec, requested, started, assertion_expiry, started_monotonic,
        )
        if cache is not None and attempt.session is not None and (
            attempt.session.generation != validated.native_generation
        ):
            raise IQUnavailable("native_session_interrupted")
        access = DelegatedAccessToken(
            expires_on=validated.expires_on, resource=resource, authority=spec.authority,
            scope_metadata=validated.scopes,
            _token=SecretStr(validated.token), _issuer=self._issuer, _binding=binding,
            _native_session=attempt.session if cache is not None else None,
            _native_generation=validated.native_generation,
        )
        self._issued.add(access)
        return access

    def token_for(self, access: DelegatedAccessToken, ctx: IQCallContext, resource: str) -> str:
        if (
            not isinstance(access, DelegatedAccessToken)
            or access._issuer is not self._issuer
            or access not in self._issued
        ):
            raise IQDenied("denied_acl", "delegated_token_not_issued")
        if access.resource != resource or not hmac.compare_digest(access._binding, _context_binding(ctx)):
            raise IQDenied("denied_acl", "delegated_token_context_mismatch")
        if access._native_session is not None and (
            access._native_session.revoked.is_set()
            or access._native_session.generation != access._native_generation
        ):
            raise IQDenied("denied_acl", "native_session_interrupted")
        if access.expires_on <= time.time() + 30:
            raise IQDenied("denied_acl", "delegated_token_expired")
        return access._token.get_secret_value()
