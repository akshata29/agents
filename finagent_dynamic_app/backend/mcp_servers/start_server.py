"""Compatibility entrypoint for the authenticated Yahoo MCP server."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_servers.main import run  # noqa: E402


if __name__ == "__main__":
    run()
