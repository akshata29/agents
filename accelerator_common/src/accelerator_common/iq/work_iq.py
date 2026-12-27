"""Read explicitly approved text documents through the Work IQ MCP server."""

from __future__ import annotations

import base64
import binascii
import re
from typing import Any
from urllib.parse import urlsplit

from .interfaces import AclMode, DataBoundary, IQCallContext, IQDenied, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .mcp_transport import delegated_mcp
from .tool_registry import ToolClass, register_tool

register_tool("work_iq.fetch", ToolClass.WORK_IQ)
register_tool("work_iq.fetch_blob", ToolClass.WORK_IQ)

_ENDPOINT = "https://workiq.svc.cloud.microsoft/mcp"
_PATH = re.compile(r"^/(?:me|sites/[A-Za-z0-9._!,~-]+)/(?:drive|drives/[A-Za-z0-9._!,~-]+)/items/[A-Za-z0-9._!,~-]+/content$")
_TEXT_TYPES = {"text/plain", "text/markdown", "text/csv", "application/json"}
_MAX_BYTES = 262_144


def _structured(result: Any) -> dict:
    if getattr(result, "isError", True):
        raise IQUnavailable("work_iq_tool_failed")
    content = getattr(result, "structuredContent", None)
    if not isinstance(content, dict):
        raise IQUnavailable("work_iq_invalid_response")
    return content


class WorkIQAdapter:
    """Only `fetch` and `fetch_blob`; no ask, preview retrieval, or writes."""

    provider = IQProvider.WORK_IQ
    backend = "work-iq-mcp"
    boundary = DataBoundary.M365_BOUNDARY
    acl_mode = AclMode.USER_ENFORCED
    kb_or_index = None
    api_version = "mcp"
    delegated_scope = "WorkIQ.Read"

    def __init__(self, *, token_broker: Any, approved_paths: tuple[str, ...]) -> None:
        if not approved_paths or any(not _PATH.fullmatch(path) for path in approved_paths):
            raise ValueError("An owner-approved set of exact document paths is required")
        self._token_broker = token_broker
        self._approved_paths = frozenset(approved_paths)

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        path = req.filters.get("work_path")
        if req.scope == "public" or set(req.filters) != {"work_path"} or path not in self._approved_paths:
            raise IQDenied("denied_acl", "work_document_not_approved")
        access = await self._token_broker.get_token(ctx, "work")
        try:
            async with delegated_mcp(_ENDPOINT, self._token_broker.token_for(access, ctx, "work")) as session:
                tools = await session.list_tools()
                if not {"fetch", "fetch_blob"} <= {tool.name for tool in tools.tools}:
                    raise IQUnavailable("work_iq_tool_contract_changed")
                self._token_broker.token_for(access, ctx, "work")
                item_path = path.removesuffix("/content")
                metadata = _structured(await session.call_tool("fetch", {"entityUrls": [item_path]}))
                items = metadata.get("results")
                if not isinstance(items, list) or len(items) != 1 or items[0].get("statusCode") != 200:
                    raise IQUnavailable("work_iq_document_unavailable")
                document = items[0].get("data")
                if not isinstance(document, dict) or document.get("id") != item_path.rsplit("/", 1)[-1]:
                    raise IQUnavailable("work_iq_document_mismatch")
                uri = document.get("webUrl")
                host = (urlsplit(uri).hostname or "").lower() if isinstance(uri, str) else ""
                if not host.endswith(".sharepoint.com"):
                    raise IQUnavailable("work_iq_missing_source_url")
                self._token_broker.token_for(access, ctx, "work")
                payload = _structured(await session.call_tool("fetch_blob", {"path": path}))
                mime = str(payload.get("contentType") or "").split(";", 1)[0].lower()
                if payload.get("statusCode") != 200 or mime not in _TEXT_TYPES:
                    raise IQUnavailable("work_iq_unsupported_document")
                size = payload.get("sizeBytes")
                encoded = payload.get("base64Content")
                if not isinstance(size, int) or size <= 0 or size > _MAX_BYTES or not isinstance(encoded, str):
                    raise IQUnavailable("work_iq_document_size_invalid")
                if len(encoded) > ((_MAX_BYTES + 2) // 3) * 4 + 4:
                    raise IQUnavailable("work_iq_document_size_invalid")
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) != size:
                    raise IQUnavailable("work_iq_document_size_invalid")
                text = raw.decode("utf-8").strip()
                if not text:
                    raise IQUnavailable("work_iq_empty_document")
                title = document.get("name")
                return [
                    SourcePassage(
                        text=text[:4000],
                        source_uri=uri,
                        source_title=title[:500] if isinstance(title, str) else None,
                        document_id=document["id"],
                    )
                ]
        except (IQDenied, IQUnavailable):
            raise
        except (binascii.Error, UnicodeError) as exc:
            raise IQUnavailable("work_iq_unsupported_document") from exc
        except Exception as exc:
            raise IQUnavailable("work_iq_unavailable") from exc
