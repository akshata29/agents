"""External MCP server registry for the finagent dynamic app (GA Agent Framework).

Each registered server is a ``agent_framework.MCPStreamableHTTPTool``. That object
is what an ``agent_framework.Agent`` accepts in ``tools=[...]``; this module only
owns the *registry* (labels, allow-lists, approval mapping, header bookkeeping).

Behaviour that differs from the retired Azure AI Agents ``McpTool`` adapter, and
why (recorded in ``.copilot-tracking/changes/2026-12-17-p02-finagent-final-implementation.md``):

* Fail-closed allow-list. The GA tool treats an empty ``allowed_tools`` list as
  "expose no tools" and ``None`` as "expose every tool the server advertises".
  The old adapter logged an empty list as "all". This registry always passes an
  explicit list to the tool, so a server exposes **nothing** until tools are named
  at registration or through :meth:`MAFMCPAdapter.allow_tool`. The allow-list
  governs what the tool offers an agent (``tool.functions``); it is not a gate on
  programmatic ``tool.call_tool(...)`` calls.
* ``require_approval`` maps ``"always"`` -> ``"always_require"`` and ``"never"`` ->
  ``"never_require"``. ``"auto"`` leaves the GA default (no approval flag set).
  Any other value is rejected instead of being passed through silently.
* Headers are read through the public ``header_provider`` hook at (re)connection
  time, so :meth:`MAFMCPAdapter.update_headers` takes effect on the next
  connection. Header *values* are never logged or returned by ``get_server_info``.
* Server URLs must be ``https``, or ``http`` on a loopback host (local development).
* Only streamable-HTTP MCP endpoints are supported. Legacy SSE endpoints are out of scope.
* ``get_tool_resources`` is gone: it returned the Azure AI Agents service-side
  ``ToolResources`` payload, which GA tools do not have. ``get_tool_definitions``
  now lists the functions the connected tool discovered (empty before connection).
* Sampling is not enabled (no chat client is handed to the tool), so a server
  cannot ask this app's model to run completions on its behalf.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

try:
    from agent_framework import MCPStreamableHTTPTool

    MAF_MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - agent-framework-core is a hard backend dependency
    MAF_MCP_AVAILABLE = False
    MCPStreamableHTTPTool = None  # type: ignore[assignment,misc]
    logger.warning("agent_framework MCP tools not available. MAF MCP adapter will be disabled.")

_APPROVAL_MODES: Dict[str, Optional[str]] = {
    "auto": None,
    "always": "always_require",
    "never": "never_require",
}
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _validate_server_url(server_url: str) -> None:
    """Allow https anywhere and http only on loopback; reject everything else."""
    parts = urlsplit(server_url or "")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("MCP server_url must be an absolute http(s) URL with a host")
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return
    raise ValueError("MCP server_url must use https (http is accepted only for localhost)")


@dataclass
class ExternalMCPServer:
    """Configuration for an external MCP server using MAF."""

    server_label: str
    server_url: str
    description: str = ""
    allowed_tools: List[str] | None = None
    require_approval: str = "auto"  # auto, always, never
    # repr=False: header values may be credentials and must not reach logs via repr().
    headers: Dict[str, str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.allowed_tools is None:
            self.allowed_tools = []
        if self.headers is None:
            self.headers = {}


class MAFMCPAdapter:
    """Registry of external MCP servers backed by GA ``MCPStreamableHTTPTool`` objects."""

    def __init__(self) -> None:
        if not MAF_MCP_AVAILABLE:
            raise ImportError(
                "agent-framework-core is required for the MAF MCP adapter. Install the "
                "backend requirements (pip install -r requirements.txt)."
            )
        self.external_servers: Dict[str, ExternalMCPServer] = {}
        self.mcp_tools: Dict[str, Any] = {}

        logger.info("MAF MCP adapter initialized")

    def register_external_server(
        self,
        server_label: str,
        server_url: str,
        description: str = "",
        allowed_tools: Optional[List[str]] = None,
        require_approval: str = "auto",
        headers: Optional[Dict[str, str]] = None,
    ) -> ExternalMCPServer:
        if require_approval not in _APPROVAL_MODES:
            raise ValueError(
                f"require_approval must be one of {sorted(_APPROVAL_MODES)}, got {require_approval!r}"
            )
        _validate_server_url(server_url)

        if server_label in self.external_servers:
            self._ensure_not_connected(server_label)
            logger.warning("Server %s already registered, updating...", server_label)

        server_config = ExternalMCPServer(
            server_label=server_label,
            server_url=server_url,
            description=description,
            allowed_tools=list(allowed_tools or []),
            require_approval=require_approval,
            headers=dict(headers or {}),
        )

        mcp_tool = MCPStreamableHTTPTool(
            server_label,
            server_url,
            description=description or None,
            # An explicit list (even empty) keeps the tool fail-closed; None would expose every tool.
            allowed_tools=list(server_config.allowed_tools),
            approval_mode=_APPROVAL_MODES[require_approval],
            header_provider=lambda _run_kwargs, _config=server_config: dict(_config.headers),
            load_prompts=False,
        )

        self.external_servers[server_label] = server_config
        self.mcp_tools[server_label] = mcp_tool

        logger.info(
            "Registered external MCP server",
            server=server_label,
            url=server_url,
            allowed_tools=len(server_config.allowed_tools),
        )

        return server_config

    def unregister_server(self, server_label: str) -> None:
        if server_label not in self.external_servers:
            raise ValueError(f"Server {server_label} not registered")
        self._ensure_not_connected(server_label)

        del self.external_servers[server_label]
        del self.mcp_tools[server_label]

        logger.info("Unregistered external MCP server", server=server_label)

    async def close(self, server_label: Optional[str] = None) -> None:
        """Close one registered tool connection, or all of them. Safe when never connected."""
        labels = [server_label] if server_label is not None else list(self.mcp_tools)
        for label in labels:
            await self.get_mcp_tool(label).close()

    def get_mcp_tool(self, server_label: str) -> Any:
        if server_label not in self.mcp_tools:
            raise ValueError(f"Server {server_label} not registered")

        return self.mcp_tools[server_label]

    def get_tool_definitions(self, server_label: str) -> List[Dict[str, Any]]:
        """Functions the tool discovered from the server (empty until it has connected)."""
        mcp_tool = self.get_mcp_tool(server_label)
        return [
            {
                "name": function.name,
                "description": function.description,
                "parameters": function.parameters(),
            }
            for function in mcp_tool.functions
        ]

    def get_all_tool_definitions(self) -> Dict[str, List[Dict[str, Any]]]:
        return {
            label: self.get_tool_definitions(label)
            for label in self.external_servers.keys()
        }

    def update_headers(
        self,
        server_label: str,
        header_name: str,
        header_value: str,
    ) -> None:
        # Validate the label first; the tool reads these headers on its next (re)connection.
        self.get_mcp_tool(server_label)

        server_config = self.external_servers[server_label]
        server_config.headers[header_name] = header_value

        logger.info(
            "Updated headers for server",
            server=server_label,
            header=header_name,
        )

    def allow_tool(self, server_label: str, tool_name: str) -> None:
        mcp_tool = self.get_mcp_tool(server_label)

        server_config = self.external_servers[server_label]
        if tool_name not in server_config.allowed_tools:
            server_config.allowed_tools.append(tool_name)
        mcp_tool.allowed_tools = list(server_config.allowed_tools)

        logger.info("Allowed tool for server", server=server_label, tool=tool_name)

    def disallow_tool(self, server_label: str, tool_name: str) -> None:
        mcp_tool = self.get_mcp_tool(server_label)

        server_config = self.external_servers[server_label]
        if tool_name in server_config.allowed_tools:
            server_config.allowed_tools.remove(tool_name)
        mcp_tool.allowed_tools = list(server_config.allowed_tools)

        logger.info("Disallowed tool for server", server=server_label, tool=tool_name)

    def list_servers(self) -> List[str]:
        return list(self.external_servers.keys())

    def get_server_info(self, server_label: str) -> Dict[str, Any]:
        if server_label not in self.external_servers:
            raise ValueError(f"Server {server_label} not registered")

        server_config = self.external_servers[server_label]
        mcp_tool = self.mcp_tools[server_label]

        return {
            "server_label": server_config.server_label,
            "server_url": server_config.server_url,
            "description": server_config.description,
            "allowed_tools": list(server_config.allowed_tools),
            "require_approval": server_config.require_approval,
            "has_headers": bool(server_config.headers),
            "connected": bool(mcp_tool.is_connected),
            "tool_count": len(self.get_tool_definitions(server_label)),
        }

    def get_all_servers_info(self) -> Dict[str, Dict[str, Any]]:
        return {label: self.get_server_info(label) for label in self.external_servers.keys()}

    def _ensure_not_connected(self, server_label: str) -> None:
        tool = self.mcp_tools.get(server_label)
        if tool is not None and tool.is_connected:
            raise RuntimeError(
                f"Server {server_label} has a live connection; await adapter.close({server_label!r}) first"
            )


def create_maf_mcp_adapter_from_config(config: Dict[str, Any]) -> MAFMCPAdapter:
    adapter = MAFMCPAdapter()

    external_servers = config.get("external_servers", {})
    for server_label, server_config in external_servers.items():
        adapter.register_external_server(
            server_label=server_label,
            server_url=server_config["server_url"],
            description=server_config.get("description", ""),
            allowed_tools=server_config.get("allowed_tools", []),
            require_approval=server_config.get("require_approval", "auto"),
            headers=server_config.get("headers", {}),
        )

    logger.info("Created MAF MCP adapter with %d servers", len(external_servers))

    return adapter


__all__ = [
    "ExternalMCPServer",
    "MAFMCPAdapter",
    "create_maf_mcp_adapter_from_config",
    "MAF_MCP_AVAILABLE",
]
