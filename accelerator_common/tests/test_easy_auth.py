"""P01-T02 / COND-SEC-04, S-17: JWKS validation, claim checks and the sample_user guard."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Optional

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from accelerator_common.identity import (
    ASSURANCE_UNVERIFIED_DEV,
    ASSURANCE_VALIDATED,
    AuthenticationError,
    EasyAuthConfig,
    authenticate_headers,
    sample_user_allowed,
    validate_bearer_token,
)

TENANT = "ed533cf4-ad8c-5955-9e26-0443d090376b"
AUD = "api://accel-test"
OID = "11111111-1111-1111-1111-111111111111"
APPID = "22222222-2222-2222-2222-222222222222"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
)
_OTHER_PEM = _OTHER_KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
)


class _FakeJwks:
    def __init__(self, public_key: Any = None, error: Optional[Exception] = None) -> None:
        self._key = public_key or _KEY.public_key()
        self._error = error

    def get_signing_key_from_jwt(self, token: str) -> Any:
        if self._error:
            raise self._error
        return SimpleNamespace(key=self._key)


def _config(**overrides: Any) -> EasyAuthConfig:
    base = dict(tenant_id=TENANT, audiences=(AUD,))
    base.update(overrides)
    return EasyAuthConfig(**base)


def _token(pem: bytes = _PRIVATE_PEM, alg: str = "RS256", **claims: Any) -> str:
    now = int(time.time())
    payload = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": AUD,
        "exp": now + 600,
        "nbf": now - 10,
        "tid": TENANT,
        "oid": OID,
        "azp": APPID,
        "preferred_username": "user@example.invalid",
        "scp": "access_as_user",
    }
    payload.update(claims)
    payload = {k: v for k, v in payload.items() if v is not None}
    return jwt.encode(payload, pem, algorithm=alg, headers={"kid": "k1"})


def test_valid_v2_token() -> None:
    principal = validate_bearer_token(_token(), _config(), _FakeJwks())
    assert principal.oid == OID and principal.tid == TENANT and principal.appid == APPID
    assert principal.identity_assurance == ASSURANCE_VALIDATED
    assert principal.principal_type == "user" and principal.can_obo
    assert "eyJ" not in repr(principal)  # token never in repr


def test_valid_v1_issuer_and_appid_claim() -> None:
    tok = _token(iss=f"https://sts.windows.net/{TENANT}/", azp=None, appid=APPID)
    assert validate_bearer_token(tok, _config(), _FakeJwks()).appid == APPID


@pytest.mark.parametrize(
    "claims, reason",
    [
        ({"exp": int(time.time()) - 3600}, "ExpiredSignatureError"),
        ({"aud": "api://someone-else"}, "InvalidAudienceError"),
        ({"iss": "https://login.microsoftonline.com/other-tenant/v2.0"}, "InvalidIssuerError"),
        ({"tid": "99999999-9999-9999-9999-999999999999"}, "tenant_mismatch"),
        ({"oid": None}, "missing_oid"),
        ({"azp": None}, "missing_appid"),
        ({"exp": None}, "MissingRequiredClaimError"),
    ],
)
def test_claim_failures(claims: dict, reason: str) -> None:
    with pytest.raises(AuthenticationError) as err:
        validate_bearer_token(_token(**claims), _config(), _FakeJwks())
    assert reason in err.value.reason


def test_wrong_signing_key_rejected() -> None:
    with pytest.raises(AuthenticationError):
        validate_bearer_token(_token(pem=_OTHER_PEM), _config(), _FakeJwks())


def test_hs256_algorithm_confusion_rejected() -> None:
    public_pem = _KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    # PyJWT refuses to HS256-sign with a PEM, so craft the token by hand (classic alg-confusion attack).
    import base64
    import hashlib
    import hmac
    import json

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps({"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": AUD,
                           "exp": int(time.time()) + 60, "tid": TENANT, "oid": OID, "azp": APPID}).encode())
    sig = b64(hmac.new(public_pem, f"{header}.{body}".encode(), hashlib.sha256).digest())
    with pytest.raises(AuthenticationError):
        validate_bearer_token(f"{header}.{body}.{sig}", _config(), _FakeJwks())


def test_alg_none_rejected() -> None:
    import base64
    import json

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    token = f"{b64(json.dumps({'alg': 'none'}).encode())}.{b64(json.dumps({'aud': AUD, 'exp': 9999999999}).encode())}."
    with pytest.raises(AuthenticationError):
        validate_bearer_token(token, _config(), _FakeJwks())


def test_unknown_kid_or_jwks_failure_is_401() -> None:
    with pytest.raises(AuthenticationError) as err:
        validate_bearer_token(_token(), _config(), _FakeJwks(error=RuntimeError("no such kid")))
    assert err.value.reason == "signing_key_unavailable"


def test_allowed_app_ids_and_roles() -> None:
    with pytest.raises(AuthenticationError) as err:
        validate_bearer_token(_token(), _config(allowed_app_ids=("someone-else",)), _FakeJwks())
    assert err.value.reason == "app_not_allowed"
    with pytest.raises(AuthenticationError):
        validate_bearer_token(_token(), _config(required_roles=("Accel.Approver",)), _FakeJwks())
    tok = _token(roles=["Accel.Approver"])
    assert validate_bearer_token(tok, _config(required_roles=("Accel.Approver",)), _FakeJwks()).roles == ("Accel.Approver",)


def test_app_only_token_is_not_obo_capable() -> None:
    tok = _token(scp=None, preferred_username=None, idtyp="app", roles=["Accel.Service"])
    principal = validate_bearer_token(tok, _config(), _FakeJwks())
    assert principal.principal_type == "app" and not principal.can_obo


# ---- header handling ---------------------------------------------------------------------


def test_forged_client_principal_headers_are_never_trusted() -> None:
    headers = {
        "x-ms-client-principal": "eyJhdXRoX3R5cCI6ImFhZCJ9",
        "x-ms-client-principal-id": OID,
        "X-MS-CLIENT-PRINCIPAL-NAME": "admin@example.invalid",
    }
    with pytest.raises(AuthenticationError) as err:
        authenticate_headers(headers, config=_config(), jwks=_FakeJwks(), env={})
    assert err.value.reason == "missing_bearer_token" and err.value.status_code == 401


def test_bearer_header_authenticates_and_scheme_is_checked() -> None:
    principal = authenticate_headers({"Authorization": f"Bearer {_token()}"}, config=_config(), jwks=_FakeJwks(), env={})
    assert principal.oid == OID
    with pytest.raises(AuthenticationError):
        authenticate_headers({"Authorization": f"Basic {_token()}"}, config=_config(), jwks=_FakeJwks(), env={})


def test_auth_not_configured_is_401() -> None:
    with pytest.raises(AuthenticationError):
        authenticate_headers({"Authorization": f"Bearer {_token()}"}, config=None, jwks=None, env={})


# ---- sample_user gate --------------------------------------------------------------------


@pytest.mark.parametrize(
    "env, allowed",
    [
        ({}, False),
        ({"ENVIRONMENT": "development"}, False),
        ({"ALLOW_DEV_SAMPLE_USER": "true"}, False),
        ({"ENVIRONMENT": "production", "ALLOW_DEV_SAMPLE_USER": "true"}, False),
        ({"ENVIRONMENT": "development", "ALLOW_DEV_SAMPLE_USER": "false"}, False),
        ({"ENVIRONMENT": "development", "ALLOW_DEV_SAMPLE_USER": "true"}, True),
    ],
)
def test_sample_user_gate_matrix(env: dict, allowed: bool) -> None:
    assert sample_user_allowed(env) is allowed
    if allowed:
        principal = authenticate_headers({}, config=None, jwks=None, env=env)
        assert principal.identity_assurance == ASSURANCE_UNVERIFIED_DEV
        assert principal.assertion is None and not principal.can_obo  # S-17: no user assertion
    else:
        with pytest.raises(AuthenticationError):
            authenticate_headers({}, config=_config(), jwks=_FakeJwks(), env=env)


def test_invalid_token_never_falls_back_to_sample_user() -> None:
    env = {"ENVIRONMENT": "development", "ALLOW_DEV_SAMPLE_USER": "true"}
    with pytest.raises(AuthenticationError):
        authenticate_headers({"Authorization": "Bearer not-a-jwt"}, config=_config(), jwks=_FakeJwks(), env=env)


def test_config_from_env() -> None:
    cfg = EasyAuthConfig.from_env({"AZURE_TENANT_ID": TENANT, "AZURE_AUTH_CLIENT_ID": "abc"})
    assert cfg.audiences == ("abc", "api://abc")
    with pytest.raises(AuthenticationError):
        EasyAuthConfig.from_env({})
