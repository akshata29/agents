"""Tests for the GA-backed MCP server registry (``app.maf.mcp_adapter``).

LABELLING: these are local unit/protocol tests. The registry tests build real
``agent_framework.MCPStreamableHTTPTool`` objects but never touch Azure. The one
protocol test talks to a real MCP server running in-process on a loopback port
(not a canned replay). None of this is live Caldova/Foundry evidence.

The protocol test needs ``tenacity`` (GA ``MCPStreamableHTTPTool.connect()`` imports it
for subscription recovery; it ships only in ``agent-framework-core[all]``) and the
``mcp`` 2.x in-process server. It skips cleanly when either is absent.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from agent_framework import MCPStreamableHTTPTool

from app.maf.mcp_adapter import (
    MAF_MCP_AVAILABLE,
    ExternalMCPServer,
    MAFMCPAdapter,
    create_maf_mcp_adapter_from_config,
)

URL = "https://mcp.example.test/mcp"


def test_ga_tool_is_available_and_adapter_builds_ga_tools() -> None:
    assert MAF_MCP_AVAILABLE is True
    adapter = MAFMCPAdapter()
    config = adapter.register_external_server("srv", URL, description="demo")

    assert isinstance(config, ExternalMCPServer)
    tool = adapter.get_mcp_tool("srv")
    assert isinstance(tool, MCPStreamableHTTPTool)
    assert tool.name == "srv"
    assert tool.url == URL
    assert tool.description == "demo"
    assert adapter.list_servers() == ["srv"]


def test_default_registration_exposes_no_tools() -> None:
    """Fail-closed: omitting the allow-list must not mean 'every tool the server has'."""
    adapter = MAFMCPAdapter()
    config = adapter.register_external_server("srv", URL)

    assert config.allowed_tools == []
    assert adapter.get_mcp_tool("srv").allowed_tools == []


def test_explicit_allow_list_is_copied_not_shared() -> None:
    adapter = MAFMCPAdapter()
    names = ["a", "b"]
    config = adapter.register_external_server("srv", URL, allowed_tools=names)
    names.append("c")

    assert config.allowed_tools == ["a", "b"]
    assert adapter.get_mcp_tool("srv").allowed_tools == ["a", "b"]


def test_allow_and_disallow_tool_update_the_ga_allow_list() -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", URL, allowed_tools=["a"])
    tool = adapter.get_mcp_tool("srv")

    adapter.allow_tool("srv", "b")
    adapter.allow_tool("srv", "b")  # idempotent
    assert tool.allowed_tools == ["a", "b"]
    assert adapter.external_servers["srv"].allowed_tools == ["a", "b"]

    adapter.disallow_tool("srv", "a")
    adapter.disallow_tool("srv", "a")  # idempotent
    adapter.disallow_tool("srv", "b")
    # Removing the last name must leave an explicit empty list (expose nothing), never None (expose all).
    assert tool.allowed_tools == []


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("auto", None), ("always", "always_require"), ("never", "never_require")],
)
def test_require_approval_maps_to_ga_approval_modes(requested: str, expected: str | None) -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", URL, require_approval=requested)

    assert adapter.get_mcp_tool("srv").approval_mode == expected
    assert adapter.get_server_info("srv")["require_approval"] == requested


def test_unknown_require_approval_is_rejected_and_nothing_is_registered() -> None:
    adapter = MAFMCPAdapter()
    with pytest.raises(ValueError, match="require_approval"):
        adapter.register_external_server("srv", URL, require_approval="sometimes")

    assert adapter.list_servers() == []


@pytest.mark.parametrize(
    "good_url",
    [
        "https://mcp.example.test/mcp",
        "http://localhost:8001/mcp",
        "http://127.0.0.1:8001/mcp",
        "http://[::1]:8001/mcp",
    ],
)
def test_accepted_server_urls(good_url: str) -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", good_url)

    assert adapter.get_server_info("srv")["server_url"] == good_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://mcp.example.test/mcp",  # cleartext to a non-loopback host
        "ftp://mcp.example.test/mcp",
        "file:///etc/passwd",
        "mcp.example.test/mcp",  # no scheme
        "https:///nohost",
        "",
    ],
)
def test_rejected_server_urls(bad_url: str) -> None:
    adapter = MAFMCPAdapter()
    with pytest.raises(ValueError, match="server_url"):
        adapter.register_external_server("srv", bad_url)

    assert adapter.list_servers() == []


def test_header_values_never_appear_in_info_or_repr() -> None:
    secret = "s3cr3t-header-value"
    adapter = MAFMCPAdapter()
    config = adapter.register_external_server("srv", URL, headers={"Authorization": secret})
    adapter.update_headers("srv", "X-Extra", secret + "-2")

    assert adapter.get_server_info("srv")["has_headers"] is True
    assert secret not in str(adapter.get_all_servers_info())
    assert secret not in repr(config)
    # The stored values are still available to the tool's header provider.
    assert config.headers == {"Authorization": secret, "X-Extra": secret + "-2"}


def test_unknown_server_label_is_rejected_everywhere() -> None:
    adapter = MAFMCPAdapter()
    for call in (
        lambda: adapter.get_mcp_tool("nope"),
        lambda: adapter.update_headers("nope", "H", "v"),
        lambda: adapter.allow_tool("nope", "t"),
        lambda: adapter.disallow_tool("nope", "t"),
        lambda: adapter.get_server_info("nope"),
        lambda: adapter.get_tool_definitions("nope"),
        lambda: adapter.unregister_server("nope"),
    ):
        with pytest.raises(ValueError, match="not registered"):
            call()


def test_unregister_and_reregister_replaces_the_tool() -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", URL, allowed_tools=["a"])
    first = adapter.get_mcp_tool("srv")

    adapter.register_external_server("srv", URL, allowed_tools=["b"])  # update in place
    second = adapter.get_mcp_tool("srv")
    assert second is not first
    assert second.allowed_tools == ["b"]

    adapter.unregister_server("srv")
    assert adapter.list_servers() == []


def test_definitions_are_empty_before_connection() -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", URL, allowed_tools=["a"])

    assert adapter.get_tool_definitions("srv") == []
    assert adapter.get_all_tool_definitions() == {"srv": []}
    info = adapter.get_server_info("srv")
    assert info["connected"] is False
    assert info["tool_count"] == 0


def test_create_from_config_registers_every_server() -> None:
    adapter = create_maf_mcp_adapter_from_config(
        {
            "external_servers": {
                "one": {"server_url": URL, "allowed_tools": ["x"], "require_approval": "always"},
                "two": {"server_url": "http://localhost:9000/mcp", "headers": {"H": "v"}},
            }
        }
    )

    assert sorted(adapter.list_servers()) == ["one", "two"]
    assert adapter.get_mcp_tool("one").allowed_tools == ["x"]
    assert adapter.get_mcp_tool("one").approval_mode == "always_require"
    assert adapter.get_mcp_tool("two").allowed_tools == []
    assert create_maf_mcp_adapter_from_config({}).list_servers() == []


async def test_close_is_safe_when_never_connected_and_idempotent() -> None:
    adapter = MAFMCPAdapter()
    adapter.register_external_server("srv", URL)

    await adapter.close()
    await adapter.close("srv")
    with pytest.raises(ValueError, match="not registered"):
        await adapter.close("nope")


# --- Protocol test against a real in-process MCP server (loopback only) -----------------------


def test_yahoo_server_imports_with_pinned_mcp_and_exposes_streamable_http() -> None:
    from mcp_servers.yahoo_finance_server import yfinance_server

    assert callable(yfinance_server.streamable_http_app)


@pytest_asyncio.fixture
async def loopback_mcp_server():
    pytest.importorskip("tenacity", reason="GA MCPStreamableHTTPTool.connect() needs tenacity (agent-framework-core[all])")
    uvicorn = pytest.importorskip("uvicorn")
    mcpserver = pytest.importorskip("mcp.server.mcpserver", reason="needs the mcp 2.x in-process server")

    server = mcpserver.MCPServer("loopback-test-server")

    @server.tool()
    def echo(text: str) -> str:
        """Echo text back."""
        return f"echo:{text}"

    @server.tool()
    def hidden(text: str) -> str:
        """Never allow-listed in these tests."""
        return "hidden-should-not-be-reachable-through-the-agent-surface"

    inner = server.streamable_http_app()
    seen_headers: list[dict[str, str]] = []

    async def app(scope, receive, send):
        if scope["type"] == "http":
            seen_headers.append({k.decode().lower(): v.decode() for k, v in scope["headers"]})
        await inner(scope, receive, send)

    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    serve_task = asyncio.create_task(uv.serve())
    for _ in range(200):
        if uv.started:
            break
        await asyncio.sleep(0.05)
    assert uv.started, "loopback MCP server did not start"
    port = uv.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp", seen_headers
    finally:
        uv.should_exit = True
        await serve_task


async def test_registered_server_connects_lists_calls_and_sends_headers(loopback_mcp_server) -> None:
    url, seen_headers = loopback_mcp_server
    adapter = MAFMCPAdapter()
    adapter.register_external_server("loop", url, description="loopback", headers={"X-Probe": "alpha"})
    tool = adapter.get_mcp_tool("loop")

    try:
        await tool.connect()
        assert tool.is_connected is True
        # Fail-closed default: connected, yet nothing is offered to an agent.
        assert [f.name for f in tool.functions] == []
        assert adapter.get_server_info("loop")["connected"] is True

        adapter.allow_tool("loop", "echo")
        assert [f.name for f in tool.functions] == ["echo"]
        definitions = adapter.get_tool_definitions("loop")
        assert [d["name"] for d in definitions] == ["echo"]
        assert "text" in definitions[0]["parameters"]["properties"]

        result = await tool.call_tool("echo", text="hi")
        # GA default tool_result_content="structured_first": the server's structured result is
        # returned as JSON text.
        assert [json.loads(content.text) for content in result] == [{"result": "echo:hi"}]

        # A live connection must be closed before the registry forgets or replaces the server.
        with pytest.raises(RuntimeError, match="live connection"):
            adapter.unregister_server("loop")
        with pytest.raises(RuntimeError, match="live connection"):
            adapter.register_external_server("loop", url)

        assert seen_headers, "server saw no requests"
        assert {h.get("x-probe") for h in seen_headers} == {"alpha"}
    finally:
        await adapter.close()

    assert tool.is_connected is False
    adapter.unregister_server("loop")  # allowed once closed
    assert adapter.list_servers() == []


async def test_header_update_applies_on_the_next_connection(loopback_mcp_server) -> None:
    url, seen_headers = loopback_mcp_server
    adapter = MAFMCPAdapter()
    adapter.register_external_server("loop", url, headers={"X-Probe": "alpha"})
    tool = adapter.get_mcp_tool("loop")

    try:
        await tool.connect()
        await adapter.close("loop")
        seen_headers.clear()

        adapter.update_headers("loop", "X-Probe", "beta")
        await tool.connect()
        assert tool.is_connected is True
        assert seen_headers, "no requests after reconnect"
        assert {h.get("x-probe") for h in seen_headers} == {"beta"}
    finally:
        await adapter.close()
