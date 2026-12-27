"""Verify the ready local backend without sending a delegated credential."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import re
import secrets
import sys


def main() -> None:
    secret = os.environ.get("FINAGENT_LOCAL_BACKEND_SECRET", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", secret):
        raise ValueError("Local backend identity is not configured")
    nonce = secrets.token_hex(32)
    expected = hmac.new(
        bytes.fromhex(secret), f"finagent-local-backend-v1:{nonce}".encode("ascii"), hashlib.sha256
    ).hexdigest()
    connection = http.client.HTTPConnection("127.0.0.1", 8000, timeout=2)
    try:
        connection.request("GET", "/_finagent/local-proof", headers={"X-Finagent-Backend-Nonce": nonce})
        response = connection.getresponse()
        proof = response.read(65).decode("ascii")
        if response.status != 200 or not hmac.compare_digest(proof, expected):
            raise ValueError("Local backend identity was not verified")
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Local backend readiness failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
