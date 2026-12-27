"""Entra JWT validation for EasyAuth-fronted apps (P01-T02, Council COND-SEC-04, seam S-17).

Security model
--------------
* **Never trust ``x-ms-client-principal*`` headers.** App Service / Container Apps EasyAuth
  sets them, but nothing here reads them: a forged header without a valid bearer token is a 401.
* The caller identity comes only from a bearer token that is cryptographically verified against
  the tenant JWKS: RS256 only, ``iss`` (v1 + v2 tenant issuers), ``aud`` (configured audiences),
  ``exp``/``nbf`` (60 s leeway), ``tid`` (must equal the configured tenant), ``oid`` and
  ``appid``/``azp`` (required).
* A ``sample_user`` is available **only** when ``ENVIRONMENT=development`` **and**
  ``ALLOW_DEV_SAMPLE_USER=true``. It carries ``identity_assurance="unverified_dev"`` and **no
  assertion**, so a downstream OBO exchange can never be attempted with it (S-17). An invalid
  token never falls back to the sample user.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, Sequence

import jwt
from jwt import PyJWKClient

logger = logging.getLogger(__name__)

ASSURANCE_VALIDATED = "entra_jwt_validated"
ASSURANCE_UNVERIFIED_DEV = "unverified_dev"

#: Headers that must never be used as an identity source (documented for tests and reviewers).
UNTRUSTED_PRINCIPAL_HEADERS = (
    "x-ms-client-principal",
    "x-ms-client-principal-id",
    "x-ms-client-principal-name",
    "x-ms-client-principal-idp",
)

_ALLOWED_ALGORITHMS = ("RS256",)
_LEEWAY_SECONDS = 60


class AuthenticationError(Exception):
    """Authentication failed; map to HTTP 401. ``reason`` is safe to log (no token material)."""

    status_code = 401

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Principal:
    """Authenticated caller. ``assertion`` is the validated bearer token (OBO input) or ``None``."""

    oid: str
    tid: str
    appid: str
    upn: Optional[str] = None
    roles: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    principal_type: str = "user"  # "user" | "app"
    identity_assurance: str = ASSURANCE_VALIDATED
    token_claims_sha256: Optional[str] = None
    assertion: Optional[str] = field(default=None, repr=False)

    @property
    def can_obo(self) -> bool:
        """True only for a cryptographically validated user token (never for sample_user)."""
        return self.identity_assurance == ASSURANCE_VALIDATED and self.principal_type == "user" and bool(self.assertion)


@dataclass(frozen=True)
class EasyAuthConfig:
    """Validation parameters for one app registration."""

    tenant_id: str
    audiences: tuple[str, ...]
    allowed_app_ids: tuple[str, ...] = ()  # optional caller allow-list (``appid``/``azp``)
    required_roles: tuple[str, ...] = ()
    jwks_uri: Optional[str] = None

    @property
    def issuers(self) -> tuple[str, ...]:
        return (
            f"https://login.microsoftonline.com/{self.tenant_id}/v2.0",
            f"https://sts.windows.net/{self.tenant_id}/",
        )

    @property
    def resolved_jwks_uri(self) -> str:
        return self.jwks_uri or f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "EasyAuthConfig":
        source = os.environ if env is None else env
        tenant = (source.get("AZURE_TENANT_ID") or "").strip()
        audiences = tuple(a.strip() for a in (source.get("AUTH_AUDIENCES") or "").split(",") if a.strip())
        client_id = (source.get("AZURE_AUTH_CLIENT_ID") or "").strip()
        if client_id and not audiences:
            audiences = (client_id, f"api://{client_id}")
        if not tenant or not audiences:
            raise AuthenticationError("auth_not_configured")
        apps = tuple(a.strip() for a in (source.get("AUTH_ALLOWED_APP_IDS") or "").split(",") if a.strip())
        return cls(tenant_id=tenant, audiences=audiences, allowed_app_ids=apps)


class SigningKeyProvider(Protocol):
    """Returns the signing key for a token (``PyJWKClient`` satisfies this)."""

    def get_signing_key_from_jwt(self, token: str) -> Any: ...


def build_jwks_client(config: EasyAuthConfig) -> SigningKeyProvider:
    """Production JWKS provider (cached keys, network fetch only on first use / rotation)."""
    return PyJWKClient(config.resolved_jwks_uri, cache_keys=True, lifespan=3600, timeout=5)


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(v for v in value.split(" ") if v)
    return tuple(str(v) for v in value)


def validate_bearer_token(token: str, config: EasyAuthConfig, jwks: SigningKeyProvider) -> Principal:
    """Cryptographically validate an Entra access token and return the :class:`Principal`."""
    try:
        signing_key = jwks.get_signing_key_from_jwt(token)
    except Exception as exc:  # unknown kid, JWKS fetch failure, malformed token
        logger.warning("auth.jwks.failed error=%s", type(exc).__name__)
        raise AuthenticationError("signing_key_unavailable") from exc

    last_error: Optional[Exception] = None
    claims: Optional[dict[str, Any]] = None
    for issuer in config.issuers:
        try:
            claims = jwt.decode(
                token,
                key=getattr(signing_key, "key", signing_key),
                algorithms=list(_ALLOWED_ALGORITHMS),
                audience=list(config.audiences),
                issuer=issuer,
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud"], "verify_signature": True},
            )
            break
        except jwt.InvalidIssuerError as exc:
            last_error = exc
            continue
        except jwt.PyJWTError as exc:
            logger.warning("auth.jwt.invalid error=%s", type(exc).__name__)
            raise AuthenticationError(f"invalid_token:{type(exc).__name__}") from exc
    if claims is None:
        raise AuthenticationError(f"invalid_token:{type(last_error).__name__ if last_error else 'unknown'}")

    tid = str(claims.get("tid") or "")
    if tid.lower() != config.tenant_id.lower():
        raise AuthenticationError("tenant_mismatch")
    oid = str(claims.get("oid") or "")
    if not oid:
        raise AuthenticationError("missing_oid")
    appid = str(claims.get("appid") or claims.get("azp") or "")
    if not appid:
        raise AuthenticationError("missing_appid")
    if config.allowed_app_ids and appid.lower() not in {a.lower() for a in config.allowed_app_ids}:
        raise AuthenticationError("app_not_allowed")

    roles = _as_tuple(claims.get("roles"))
    if config.required_roles and not set(config.required_roles) <= set(roles):
        raise AuthenticationError("missing_role")

    principal_type = "app" if str(claims.get("idtyp") or "").lower() == "app" or not (
        claims.get("scp") or claims.get("upn") or claims.get("preferred_username")
    ) else "user"
    return Principal(
        oid=oid,
        tid=tid,
        appid=appid,
        upn=claims.get("upn") or claims.get("preferred_username"),
        roles=roles,
        scopes=_as_tuple(claims.get("scp")),
        principal_type=principal_type,
        identity_assurance=ASSURANCE_VALIDATED,
        token_claims_sha256=hashlib.sha256(
            json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        assertion=token,
    )


def sample_user_allowed(env: Optional[Mapping[str, str]] = None) -> bool:
    """``sample_user`` gate: ``ENVIRONMENT=development`` AND ``ALLOW_DEV_SAMPLE_USER=true``."""
    source = os.environ if env is None else env
    return (source.get("ENVIRONMENT") or "").strip().lower() == "development" and (
        (source.get("ALLOW_DEV_SAMPLE_USER") or "").strip().lower() == "true"
    )


def sample_user() -> Principal:
    """Dev-only principal: unverified, no assertion, can never be used for OBO."""
    return Principal(
        oid="00000000-0000-0000-0000-000000000001",
        tid="00000000-0000-0000-0000-000000000000",
        appid="00000000-0000-0000-0000-000000000000",
        upn="sample.user@example.invalid",
        principal_type="user",
        identity_assurance=ASSURANCE_UNVERIFIED_DEV,
        assertion=None,
    )


def _bearer_from_headers(headers: Mapping[str, str]) -> Optional[str]:
    lowered = {k.lower(): v for k, v in headers.items()}
    value = lowered.get("authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError("malformed_authorization_header")
    return token.strip()


def authenticate_headers(
    headers: Mapping[str, str],
    *,
    config: Optional[EasyAuthConfig],
    jwks: Optional[SigningKeyProvider],
    env: Optional[Mapping[str, str]] = None,
) -> Principal:
    """Authenticate a request from its headers.

    Only ``Authorization: Bearer <jwt>`` is considered; ``x-ms-client-principal*`` is ignored.
    With no token the dev ``sample_user`` is returned only when explicitly permitted; otherwise
    :class:`AuthenticationError` (401).
    """
    token = _bearer_from_headers(headers)
    if token is None:
        if sample_user_allowed(env):
            logger.warning("auth.sample_user.used identity_assurance=%s", ASSURANCE_UNVERIFIED_DEV)
            return sample_user()
        raise AuthenticationError("missing_bearer_token")
    if config is None or jwks is None:
        raise AuthenticationError("auth_not_configured")
    return validate_bearer_token(token, config, jwks)


def audiences_from(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(v for v in values if v)
