"""Read-only Microsoft 365 Copilot Retrieval against one approved SharePoint folder."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .interfaces import AclMode, DataBoundary, IQCallContext, IQDenied, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .tool_registry import ToolClass, register_tool
from .work_iq_retrieval import _scope_parts

register_tool("m365_copilot_retrieval", ToolClass.WORK_IQ)
_SAFE_SCOPE_PATH = re.compile(r"^/sites/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+){2,}$")
_ROOT_FOLDER_PATH = re.compile(r"^/Shared Documents/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_GRAPH_ID = re.compile(r"^[A-Za-z0-9._!~-]{1,256}$")
_DOCUMENT_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,254}$")


def _approved_documents(raw: str | None) -> tuple[tuple[str, str, str], ...]:
    if not raw:
        return ()
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("Invalid approved Microsoft 365 document bindings") from None
    if not isinstance(items, list) or not items or len(items) > 20:
        raise ValueError("Invalid approved Microsoft 365 document bindings")
    documents: list[tuple[str, str, str]] = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"drive_id", "item_id", "name"}:
            raise ValueError("Invalid approved Microsoft 365 document bindings")
        drive_id, item_id, name = item["drive_id"], item["item_id"], item["name"]
        if (
            not isinstance(drive_id, str) or not _GRAPH_ID.fullmatch(drive_id) or drive_id in {".", ".."}
            or not isinstance(item_id, str) or not _GRAPH_ID.fullmatch(item_id) or item_id in {".", ".."}
            or not isinstance(name, str) or not _DOCUMENT_NAME.fullmatch(name)
        ):
            raise ValueError("Invalid approved Microsoft 365 document bindings")
        documents.append((drive_id, item_id, name))
    if len({(drive, item) for drive, item, _ in documents}) != len(documents) or len(
        {name.casefold() for _, _, name in documents}
    ) != len(documents):
        raise ValueError("Invalid approved Microsoft 365 document bindings")
    return tuple(documents)


def approved_documents_configured(raw: str | None) -> bool:
    try:
        return bool(_approved_documents(raw))
    except ValueError:
        return False


def _is_root_library_folder(raw_path: str, decoded_path: str) -> bool:
    parts = decoded_path.split("/")
    return bool(
        _ROOT_FOLDER_PATH.fullmatch(decoded_path)
        and parts[2].lower() != "forms"
        and raw_path.rstrip("/") == quote(decoded_path, safe="/-._~")
    )


class M365CopilotRetrievalAdapter:
    """Call Graph Copilot Retrieval, not Graph file download or Work IQ MCP."""

    provider = IQProvider.WORK_IQ
    backend = "microsoft-365-copilot-retrieval-v1"
    boundary = DataBoundary.M365_BOUNDARY
    acl_mode = AclMode.USER_ENFORCED
    kb_or_index = None
    api_version = "v1.0"
    delegated_scope = "Files.Read.All Sites.Read.All"

    def __init__(
        self, *, token_broker: Any, approved_scope_url: str, enabled: bool, consent_reference: str | None,
        approved_documents: str | None = None,
    ):
        self._scope = _scope_parts(approved_scope_url)
        parsed = urlsplit(approved_scope_url)
        if not (
            _SAFE_SCOPE_PATH.fullmatch(parsed.path)
            or _is_root_library_folder(parsed.path, self._scope[1])
        ):
            raise ValueError("A narrow canonical SharePoint folder is required")
        if consent_reference is not None and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", consent_reference):
            raise ValueError("Consent reference must be a bounded identifier")
        self._url = approved_scope_url.rstrip("/")
        self._documents = _approved_documents(approved_documents)
        self._broker = token_broker
        self._enabled = enabled
        self._consent_reference = consent_reference

    @property
    def approval_references(self) -> dict[str, str]:
        return {"m365_read_consent": self._consent_reference or ""}

    def preflight(self, req: IQRequest, ctx: IQCallContext) -> None:
        if not self._enabled or not self._consent_reference:
            raise IQDenied("denied_flag", "m365_retrieval_consent_required")
        if not self._documents:
            raise IQDenied("denied_acl", "m365_exact_documents_required")
        if req.scope == "public" or req.filters != {"m365_url": self._url}:
            raise IQDenied("denied_acl", "m365_retrieval_scope_not_approved")
        if len(req.query) > 1500:
            raise IQDenied("denied_mode", "m365_query_too_long")

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        self.preflight(req, ctx)
        access = await self._broker.get_token(ctx, "m365_retrieval")
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
                async def verify_binding(document: tuple[str, str, str]) -> None:
                    drive_id, item_id, name = document
                    response = await client.get(
                        f"https://graph.microsoft.com/v1.0/drives/{quote(drive_id, safe='!._~-')}"
                        f"/items/{quote(item_id, safe='!._~-')}",
                        headers={"Authorization": f"Bearer {self._broker.token_for(access, ctx, 'm365_retrieval')}"},
                        params={"$select": "id,name,webUrl,parentReference,file"},
                    )
                    response.raise_for_status()
                    item = response.json()
                    parent = item.get("parentReference") if isinstance(item, dict) else None
                    try:
                        host, path = _scope_parts(item.get("webUrl")) if isinstance(item, dict) else ("", "")
                    except ValueError:
                        raise IQDenied("denied_acl", "m365_document_binding_mismatch") from None
                    if not (
                        isinstance(item, dict) and item.get("id") == item_id and item.get("name") == name
                        and isinstance(item.get("file"), dict) and isinstance(parent, dict)
                        and parent.get("driveId") == drive_id and host == self._scope[0]
                        and path == f"{self._scope[1]}/{name}"
                    ):
                        raise IQDenied("denied_acl", "m365_document_binding_mismatch")

                for document in self._documents:
                    await verify_binding(document)
                passages: list[SourcePassage] = []
                for document in self._documents:
                    name = document[2]
                    exact_url = f"{self._url}/{quote(name, safe='-._~')}"
                    extension = name.rpartition(".")[2] if "." in name else ""
                    filter_expression = f'Path="{exact_url}"'
                    if re.fullmatch(r"[A-Za-z0-9]{1,16}", extension):
                        filter_expression += f' AND FileExtension="{extension}"'
                    response = await client.post(
                        "https://graph.microsoft.com/v1.0/copilot/retrieval",
                        headers={"Authorization": f"Bearer {self._broker.token_for(access, ctx, 'm365_retrieval')}"},
                        json={
                            "queryString": req.query,
                            "dataSource": "sharePoint",
                            "filterExpression": filter_expression,
                            "resourceMetadata": ["title"],
                            "maximumNumberOfResults": req.top_k,
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
                    hits = data.get("retrievalHits") if isinstance(data, dict) else None
                    if not isinstance(hits, list):
                        raise IQUnavailable("m365_retrieval_invalid_response")
                    for hit in hits:
                        url = hit.get("webUrl") if isinstance(hit, dict) else None
                        extracts = hit.get("extracts") if isinstance(hit, dict) else None
                        if not isinstance(url, str) or not isinstance(extracts, list):
                            raise IQUnavailable("m365_retrieval_missing_source")
                        try:
                            host, path = _scope_parts(url)
                        except ValueError:
                            raise IQDenied("denied_acl", "m365_retrieval_scope_mismatch") from None
                        if host != self._scope[0] or path != f"{self._scope[1]}/{name}":
                            raise IQDenied("denied_acl", "m365_retrieval_scope_mismatch")
                        metadata = hit.get("resourceMetadata") or {}
                        title = metadata.get("title") if isinstance(metadata, dict) else None
                        for extract in extracts:
                            text = extract.get("text") if isinstance(extract, dict) else None
                            if not isinstance(text, str) or not text.strip():
                                continue
                            passages.append(SourcePassage(
                                text=text[:4000], source_uri=url,
                                source_title=title[:500] if isinstance(title, str) else None,
                                relevance_score=extract.get("relevanceScore"),
                            ))
                for document in self._documents:
                    await verify_binding(document)
            return passages[:req.top_k]
        except (IQDenied, IQUnavailable):
            raise
        except Exception as exc:
            raise IQUnavailable("m365_retrieval_unavailable") from exc
