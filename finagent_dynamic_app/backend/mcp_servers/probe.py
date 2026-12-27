"""Verify authenticated MCP protocol readiness without calling a market-data tool."""

from __future__ import annotations

import asyncio
import os
import sys

from agent_framework import MCPStreamableHTTPTool


async def main() -> None:
    key = os.environ.get("MCP_API_KEY")
    if not key:
        raise RuntimeError("MCP authentication is not configured")
    client = MCPStreamableHTTPTool(
        "yahoo_probe", "http://127.0.0.1:8001/mcp",
        allowed_tools=["get_stock_info"], static_headers={"X-API-Key": key}, load_prompts=False,
    )
    try:
        await client.connect()
        if not any(tool.name == "get_stock_info" for tool in client.functions):
            raise RuntimeError("Yahoo MCP tool catalog is unavailable")
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Yahoo MCP readiness check failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
