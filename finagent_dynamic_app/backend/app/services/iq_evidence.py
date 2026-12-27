"""Persist IQ provenance without storing query text or source passages."""

from __future__ import annotations

from accelerator_common.iq import CitationRecord
from accelerator_common.persistence.cosmos_store import CosmosStore


class CosmosIQEvidence:
    """Use existing infrastructure; container creation remains a deployment action."""

    def __init__(self, store: CosmosStore, *, citations_container: str) -> None:
        if citations_container not in {"iq_citations", "iq_retrieval_audit"}:
            raise ValueError("An approved IQ citation container is required")
        self._store = store
        self._citations_container = citations_container

    async def write_audit(self, record: dict) -> None:
        await self._store.upsert("iq_retrieval_audit", {"id": record["retrieval_id"], **record})

    async def write_citations(self, citations: list[CitationRecord]) -> None:
        for citation in citations:
            data = citation.model_dump(mode="json")
            await self._store.create(self._citations_container, {"id": citation.citation_id, **data})
