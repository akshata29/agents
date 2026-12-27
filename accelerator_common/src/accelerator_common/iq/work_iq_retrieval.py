"""Flagged native Work IQ MCP retrieval for one approved SharePoint scope."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlsplit

from .interfaces import AclMode, DataBoundary, IQCallContext, IQDenied, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .mcp_transport import delegated_mcp
from .tool_registry import ToolClass, register_tool
from .work_iq import _ENDPOINT, _structured

register_tool("work_iq.retrieve", ToolClass.WORK_IQ)

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SHAREPOINT_HOST = re.compile(rf"(?=^.{{1,253}}$)(?:{_DNS_LABEL}\.)+sharepoint\.com\Z", re.ASCII)


def _scope_parts(url: str) -> tuple[str, str]:
    if not isinstance(url, str) or url[:8].lower() != "https://" or any(
        ord(char) < 32 or ord(char) == 127 for char in url
    ):
        raise ValueError("invalid_sharepoint_scope_authority")
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        raise ValueError("invalid_sharepoint_scope_authority") from None
    if (
        parsed.scheme != "https"
        or not _SHAREPOINT_HOST.fullmatch(hostname)
        or not parsed.netloc.isascii()
        or parsed.netloc.lower() not in {hostname, f"{hostname}:443"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or port not in (None, 443)
    ):
        raise ValueError("invalid_sharepoint_scope_authority")
    path = unquote(parsed.path).rstrip("/")
    if (
        not path or "\\" in path or "%" in path or any(ord(char) < 32 for char in path)
        or any(part in {"", ".", ".."} for part in path.split("/")[1:])
    ):
        raise ValueError("An approved canonical SharePoint URL is required")
    return hostname, path


class WorkIQRetrievalAdapter:
    """Call only `retrieve`; the privileged scope needs a separate recorded exception."""

    provider = IQProvider.WORK_IQ
    backend = "work-iq-mcp-retrieve-preview"
    boundary = DataBoundary.M365_BOUNDARY
    acl_mode = AclMode.USER_ENFORCED
    kb_or_index = None
    api_version = "mcp"
    delegated_scope = "WorkIQAgent.Ask"

    def __init__(
        self,
        *,
        token_broker: Any,
        approved_scope_url: str,
        preview_enabled: bool,
        preview_acceptance_id: str | None,
        privilege_exception_id: str | None,
    ) -> None:
        self._scope = _scope_parts(approved_scope_url)
        self._scope_url = approved_scope_url
        self._token_broker = token_broker
        self._preview_enabled = preview_enabled
        self._preview_acceptance_id = preview_acceptance_id
        self._privilege_exception_id = privilege_exception_id
        if any(
            value is not None and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", value)
            for value in (preview_acceptance_id, privilege_exception_id)
        ):
            raise ValueError("Approval references must be bounded identifiers")

    @property
    def approval_references(self) -> dict[str, str]:
        return {
            "preview_acceptance": self._preview_acceptance_id or "",
            "privilege_exception": self._privilege_exception_id or "",
        }

    def preflight(self, req: IQRequest, ctx: IQCallContext) -> None:
        if not (
            self._preview_enabled
            and self._preview_acceptance_id
            and self._preview_acceptance_id.strip()
            and self._privilege_exception_id
            and self._privilege_exception_id.strip()
        ):
            raise IQDenied("denied_flag", "work_retrieval_approval_required")
        if req.scope == "public" or req.filters != {"work_url": self._scope_url}:
            raise IQDenied("denied_acl", "work_retrieval_scope_not_approved")

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        self.preflight(req, ctx)
        access = await self._token_broker.get_token(ctx, "work_retrieval")
        try:
            async with delegated_mcp(_ENDPOINT, self._token_broker.token_for(access, ctx, "work_retrieval")) as session:
                listing = await session.list_tools()
                tools = [item for item in listing.tools if item.name == "retrieve"]
                if len(tools) != 1:
                    raise IQUnavailable("work_retrieval_tool_contract_changed")
                schema = tools[0].inputSchema
                properties = schema.get("properties") if isinstance(schema, dict) else None
                if not isinstance(properties, dict) or not {"query", "strategy", "capabilities"} <= set(properties):
                    raise IQUnavailable("work_retrieval_tool_contract_changed")
                self._token_broker.token_for(access, ctx, "work_retrieval")
                payload = _structured(await session.call_tool(
                    "retrieve",
                    {
                        "query": req.query,
                        "strategy": "grounding",
                        "capabilities": [{
                            "name": "OneDriveAndSharePoint",
                            "items_by_url": [{"url": self._scope_url}],
                        }],
                    },
                ))
                data = payload.get("application/vnd.ms-workiq.retrieval")
                if not isinstance(data, dict) or data.get("stoppedReason") != "completed":
                    raise IQUnavailable("work_retrieval_failed")
                hits = data.get("results")
                if not isinstance(hits, list):
                    raise IQUnavailable("work_retrieval_invalid_response")
                passages: list[SourcePassage] = []
                for hit in hits:
                    if not isinstance(hit, dict) or hit.get("contentProtection") != "allowed":
                        raise IQDenied("denied_acl", "work_content_protection_not_allowed")
                    url, text = hit.get("webUrl"), hit.get("markdown")
                    if not isinstance(url, str) or not isinstance(text, str) or not text.strip():
                        raise IQUnavailable("work_retrieval_missing_source")
                    host, path = _scope_parts(url)
                    if host != self._scope[0] or not (path == self._scope[1] or path.startswith(self._scope[1] + "/")):
                        raise IQDenied("denied_acl", "work_retrieval_scope_mismatch")
                    metadata = hit.get("resourceMetadata") or {}
                    document = metadata.get("document") if isinstance(metadata, dict) else None
                    title = document.get("title") if isinstance(document, dict) else None
                    label = hit.get("sensitivityLabel")
                    label = label.get("displayName") if isinstance(label, dict) else None
                    if isinstance(label, str):
                        title = f"{title or 'Work IQ source'} · sensitivity: {label}"
                    passages.append(SourcePassage(
                        text=text[:4000],
                        source_uri=url,
                        source_title=title[:500] if isinstance(title, str) else None,
                        document_id=str(hit["resourceId"]) if hit.get("resourceId") else None,
                        relevance_score=hit.get("relevanceScore"),
                    ))
                return passages[:req.top_k]
        except (IQDenied, IQUnavailable):
            raise
        except Exception as exc:
            raise IQUnavailable("work_retrieval_unavailable") from exc
