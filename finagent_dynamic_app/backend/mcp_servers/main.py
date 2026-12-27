"""Authenticated loopback Streamable HTTP endpoint for Yahoo Finance MCP."""

from __future__ import annotations

import hmac
import os
from typing import Any

from starlette.responses import JSONResponse

from .yahoo_finance_server import yfinance_server

_mcp_app = yfinance_server.streamable_http_app()


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] != "http":
        await _mcp_app(scope, receive, send)
        return
    expected = os.environ.get("MCP_API_KEY", "")
    if scope.get("path") == "/health":
        response = JSONResponse(
            {"service": "yahoo-finance-mcp", "ready": bool(expected)},
            status_code=200 if expected else 503,
        )
        await response(scope, receive, send)
        return
    headers = dict(scope.get("headers", []))
    supplied = headers.get(b"x-api-key", b"")
    if not expected or not hmac.compare_digest(supplied, expected.encode("utf-8")):
        response = JSONResponse({"error": "MCP authentication required"}, status_code=401 if expected else 503)
        await response(scope, receive, send)
        return
    await _mcp_app(scope, receive, send)


def run() -> None:
    if not os.environ.get("MCP_API_KEY"):
        raise RuntimeError("MCP_API_KEY must be configured before starting Yahoo MCP")
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8001, log_level="info")


if __name__ == "__main__":
    run()
