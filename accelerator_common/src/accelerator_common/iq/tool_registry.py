"""Neutral tool taxonomy shared by IQ and the evaluation selector."""

from __future__ import annotations

from enum import StrEnum


class ToolClass(StrEnum):
    FUNCTION = "function"
    MCP = "mcp"
    FILE_SEARCH = "file_search"
    FOUNDRY_IQ = "foundry_iq"
    WEB_IQ = "web_iq"
    WORK_IQ = "work_iq"
    FABRIC_IQ = "fabric_iq"
    CODE_INTERPRETER = "code_interpreter"
    UNKNOWN = "unknown"


_TOOLS: dict[str, ToolClass] = {
    "foundry_iq": ToolClass.FOUNDRY_IQ,
    "web_iq": ToolClass.WEB_IQ,
    "work_iq": ToolClass.WORK_IQ,
    "fabric_iq": ToolClass.FABRIC_IQ,
    "code_interpreter": ToolClass.CODE_INTERPRETER,
    "file_search": ToolClass.FILE_SEARCH,
}


def register_tool(name: str, tool_class: ToolClass) -> None:
    """Register a qualified name without allowing one integration to reclassify another."""
    if not name or tool_class == ToolClass.UNKNOWN:
        raise ValueError("A named, known tool class is required")
    previous = _TOOLS.get(name)
    if previous is not None and previous != tool_class:
        raise ValueError("Tool name is already registered for another class")
    _TOOLS[name] = tool_class


def resolve_tool(name: str) -> ToolClass:
    """Unknown tools are restricted, irrespective of reported MCP/function type."""
    return _TOOLS.get(name, ToolClass.UNKNOWN)
