"""One short-lived authenticated MCP session with no automatic tool retries."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator


@asynccontextmanager
async def delegated_mcp(endpoint: str, token: str) -> AsyncIterator[object]:
    from httpx2 import AsyncClient
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
        follow_redirects=False,
    ) as client:
        async with streamable_http_client(endpoint, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
