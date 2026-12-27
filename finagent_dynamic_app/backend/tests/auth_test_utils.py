"""Local RSA-signed Entra access tokens for authentication tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
import pytest

TENANT_ID = "11111111-1111-1111-1111-111111111111"
AUDIENCE = "22222222-2222-2222-2222-222222222222"
_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_KEY = _PRIVATE_KEY.public_key()


class _TestJwks:
    def get_signing_key_from_jwt(self, token: str):
        return SimpleNamespace(key=_PUBLIC_KEY)


def configure_test_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.auth import ownership

    monkeypatch.setenv("AZURE_TENANT_ID", TENANT_ID)
    monkeypatch.setenv("AUTH_AUDIENCES", AUDIENCE)
    monkeypatch.setattr(ownership, "_jwks_for", lambda _config: _TestJwks())


def bearer_headers(user: str, *, app_only: bool = False, delegated: bool = True) -> Dict[str, str]:
    now = datetime.now(timezone.utc)
    claims = {
        "iss": f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
        "aud": AUDIENCE,
        "tid": TENANT_ID,
        "oid": user,
        "appid": "33333333-3333-3333-3333-333333333333",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    if app_only:
        claims["idtyp"] = "app"
    else:
        claims["upn"] = f"{user}@example.test"
        if delegated:
            claims["scp"] = "access_as_user"
    token = jwt.encode(claims, _PRIVATE_KEY, algorithm="RS256")
    return {"Authorization": f"Bearer {token}"}
