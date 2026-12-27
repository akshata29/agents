"""Native Azure AI Search knowledge-base retrieval for the public FinAgent corpus."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from accelerator_common.identity.credentials import require_keyless_credential

from .interfaces import AclMode, DataBoundary, IQCallContext, IQDenied, IQProvider, IQRequest, IQUnavailable, SourcePassage
from .tool_registry import ToolClass, register_tool

register_tool("foundry_iq.retrieve", ToolClass.FOUNDRY_IQ)

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class FoundryIQAdapter:
    """Query a specifically configured public SEC knowledge base using the GA SDK."""

    provider = IQProvider.FOUNDRY_IQ
    backend = "azure-search-kb@2026-10-01"
    # Local public endpoints are permitted, but this process cannot attest a private VNet path.
    boundary = DataBoundary.AZURE_NETWORK_UNVERIFIED
    acl_mode = AclMode.SERVICE_PUBLIC_CORPUS
    api_version = "2026-10-01"

    def __init__(
        self,
        *,
        endpoint: str,
        knowledge_base: str,
        knowledge_source: str,
        credential: Any,
        require_user_acl: bool = True,
        content_field: str = "content",
    ) -> None:
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".search.windows.net")
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.username
            or parsed.password
        ):
            raise ValueError("A trusted Azure AI Search endpoint is required")
        if not _NAME.fullmatch(knowledge_base) or not _NAME.fullmatch(knowledge_source):
            raise ValueError("A configured knowledge base and source are required")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", content_field):
            raise ValueError("Invalid source content field")
        self._endpoint = endpoint.rstrip("/")
        self.kb_or_index = knowledge_base
        self._source = knowledge_source
        self._credential = require_keyless_credential(credential, component="Foundry IQ")
        self._require_user_acl = require_user_acl
        self._content_field = content_field

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]:
        # A public service identity is never an acceptable substitute for user-scoped ACLs.
        # Protected-source support remains closed until delegated-token and ACL-canary evidence exists.
        if self._require_user_acl or req.scope != "public":
            raise IQDenied("denied_acl", "search_delegation_not_verified")
        ticker = req.filters.get("ticker")
        if (
            req.effort != "minimal"
            or set(req.filters) != {"ticker"}
            or not isinstance(ticker, str)
            or not _TICKER.fullmatch(ticker)
        ):
            raise IQDenied("denied_mode", "unsupported_search_options")
        from azure.search.documents.knowledgebases.aio import KnowledgeBaseRetrievalClient
        from azure.search.documents.indexes.aio import SearchIndexClient
        from azure.search.documents.knowledgebases.models import (
            KnowledgeBaseRetrievalRequest,
            KnowledgeRetrievalMinimalReasoningEffort,
            KnowledgeRetrievalSemanticIntent,
            SearchIndexKnowledgeSourceParams,
        )

        retrieval = KnowledgeBaseRetrievalRequest(
            intents=[KnowledgeRetrievalSemanticIntent(search=req.query)],
            retrieval_reasoning_effort=KnowledgeRetrievalMinimalReasoningEffort(),
            output_mode="extractiveData",
            include_activity=True,
            max_runtime_in_seconds=30,
            max_output_documents=req.top_k,
            max_output_size_in_tokens=5000,
            knowledge_source_params=[
                SearchIndexKnowledgeSourceParams(
                    knowledge_source_name=self._source,
                    include_references=True,
                    include_reference_source_data=True,
                    always_query_source=True,
                    fail_on_error=True,
                    max_output_documents=50,
                    filter_add_on=f"ticker eq '{ticker}'",
                )
            ],
        )
        try:
            async with SearchIndexClient(
                endpoint=self._endpoint,
                credential=self._credential,
                api_version=self.api_version,
            ) as index_client:
                kb = await index_client.get_knowledge_base(self.kb_or_index)
                source = await index_client.get_knowledge_source(self._source)
            source_names = [item.name for item in kb.knowledge_sources or []]
            if source_names != [self._source] or str(source.kind) != "searchIndex":
                raise IQUnavailable("foundry_iq_unapproved_sources")
            async with KnowledgeBaseRetrievalClient(
                endpoint=self._endpoint,
                credential=self._credential,
                api_version=self.api_version,
                knowledge_base_name=self.kb_or_index,
            ) as client:
                response = await client.retrieve(retrieval)
        except IQUnavailable:
            raise
        except Exception as exc:
            raise IQUnavailable("foundry_iq_unavailable") from exc

        passages: list[SourcePassage] = []
        references = response.references or []
        activities = {
            activity.id: getattr(activity, "knowledge_source_name", None)
            for activity in response.activity or []
        }
        for ref in references:
            if activities.get(getattr(ref, "activity_source", None)) != self._source:
                raise IQUnavailable("foundry_iq_source_not_verified")
            data = ref.source_data or {}
            content = data.get(self._content_field)
            if data.get("ticker") != ticker:
                raise IQUnavailable("foundry_iq_ticker_mismatch")
            # Search's citation URL can target its own index. The public filing URL
            # must come from the approved index's retrievable source metadata.
            url = data.get("source_uri") or getattr(ref, "citation_url", None)
            if not isinstance(content, str) or not content.strip() or not isinstance(url, str):
                raise IQUnavailable("foundry_iq_missing_source_data")
            # This adapter is deliberately limited to public SEC filings, not arbitrary indexes.
            if (urlsplit(url).hostname or "").lower() not in {"sec.gov", "www.sec.gov"}:
                raise IQUnavailable("foundry_iq_non_sec_source")
            passages.append(
                SourcePassage(
                    text=content[:4000],
                    source_uri=url,
                    source_title=data.get("title") if isinstance(data.get("title"), str) else None,
                    document_id=str(ref.doc_key) if getattr(ref, "doc_key", None) is not None else None,
                    relevance_score=getattr(ref, "reranker_score", None),
                )
            )
        if not references and response.response:
            raise IQUnavailable("foundry_iq_missing_citations")
        return passages[:req.top_k]
