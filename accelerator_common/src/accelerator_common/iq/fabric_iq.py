"""Query a customer-selected, published Fabric data agent through delegated MCP."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from .interfaces import AclMode, DataBoundary, IQCallContext, IQDenied, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .mcp_transport import delegated_mcp
from .tool_registry import ToolClass, register_tool

register_tool("fabric_iq.query", ToolClass.FABRIC_IQ)
_WRITE_TOOLS = frozenset({"create_entity", "update_entity", "delete_entity", "do_action", "call_function"})


class FabricIQAdapter:
    """Call only the configured published data-agent query tool."""

    provider = IQProvider.FABRIC_IQ
    backend = "fabric-data-agent-mcp"
    boundary = DataBoundary.FABRIC_BOUNDARY_MAY_EXIT
    acl_mode = AclMode.USER_ENFORCED
    api_version = "mcp"
    delegated_scope = "DataAgent.Execute.All"

    def __init__(
        self,
        *,
        token_broker: Any,
        workspace_id: str,
        agent_id: str,
        approved_workspace_id: str,
        approved_model_id: str,
        tool_name: str,
        question_argument: str,
    ) -> None:
        try:
            workspace, agent = str(UUID(workspace_id)), str(UUID(agent_id))
            approved_workspace, approved_model = str(UUID(approved_workspace_id)), str(UUID(approved_model_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("An approved Fabric workspace, data agent and model are required") from exc
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tool_name) or tool_name in _WRITE_TOOLS:
            raise ValueError("An approved Fabric data-agent tool name is required")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", question_argument):
            raise ValueError("An approved Fabric question argument is required")
        self._token_broker = token_broker
        self._tool_name = tool_name
        self._question_argument = question_argument
        self._workspace_id = workspace
        self.approved_source = (approved_workspace, approved_model)
        self._endpoint = f"https://api.fabric.microsoft.com/v1/mcp/workspaces/{workspace}/dataagents/{agent}/agent"
        self.kb_or_index = agent

    def preflight(self, req: IQRequest, ctx: IQCallContext) -> None:
        if req.scope == "public" or req.filters:
            raise IQDenied("denied_acl", "fabric_query_scope_invalid")
        if self._workspace_id != self.approved_source[0]:
            raise IQDenied("denied_acl", "fabric_workspace_not_approved")
        # A configured agent ID cannot prove which sources its published revision uses.
        raise IQDenied("denied_acl", "fabric_published_source_binding_unverified")

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        self.preflight(req, ctx)
        access = await self._token_broker.get_token(ctx, "fabric")
        try:
            async with delegated_mcp(self._endpoint, self._token_broker.token_for(access, ctx, "fabric")) as session:
                listing = await session.list_tools()
                if len(listing.tools) != 1 or listing.tools[0].name != self._tool_name:
                    raise IQUnavailable("fabric_tool_contract_changed")
                tool = listing.tools[0]
                schema = tool.inputSchema
                properties = schema.get("properties") if isinstance(schema, dict) else None
                required = schema.get("required", []) if isinstance(schema, dict) else []
                annotations = getattr(tool, "annotations", None)
                if (
                    not isinstance(properties, dict)
                    or not isinstance(properties.get(self._question_argument), dict)
                    or properties[self._question_argument].get("type") != "string"
                    or not isinstance(required, list)
                    or any(name != self._question_argument for name in required)
                    or (annotations is not None and getattr(annotations, "readOnlyHint", None) is False)
                ):
                    raise IQUnavailable("fabric_tool_contract_changed")
                self._token_broker.token_for(access, ctx, "fabric")
                result = await session.call_tool(self._tool_name, {self._question_argument: req.query})
                if getattr(result, "isError", True):
                    raise IQUnavailable("fabric_query_failed")
                texts = [
                    block.text for block in (getattr(result, "content", None) or [])
                    if getattr(block, "type", None) == "text" and isinstance(getattr(block, "text", None), str)
                ]
                text = "\n".join(part for part in texts if part.strip()).strip()
                if not text:
                    raise IQUnavailable("fabric_response_unavailable")
                return [
                    SourcePassage(
                        text=text[:4000],
                        source_uri=self._endpoint,
                        source_title="Fabric Data Agent generated response",
                        document_id=self.kb_or_index,
                    )
                ]
        except (IQDenied, IQUnavailable):
            raise
        except Exception as exc:
            raise IQUnavailable("fabric_iq_unavailable") from exc
