"""One policy, safety and evidence boundary for live IQ retrieval."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from accelerator_common.settings.feature_flags import FeatureFlags

from .interfaces import (
    AclMode,
    CitationRecord,
    IQCallContext,
    IQDenied,
    IQEvidenceStore,
    IQPassage,
    IQProvider,
    IQRequest,
    IQResult,
    IQRetriever,
    IQSafety,
    IQUnavailable,
    RunMode,
)

_FLAGS = {
    IQProvider.FOUNDRY_IQ: "IQ_FOUNDRY_ENABLED",
    IQProvider.WEB_IQ: "IQ_WEB_ENABLED",
    IQProvider.WORK_IQ: "IQ_WORK_ENABLED",
    IQProvider.FABRIC_IQ: "IQ_FABRIC_ENABLED",
}


def _public_source_uri(uri: str) -> str:
    """Keep only an actual HTTPS source; never persist signed/query-bearing URLs."""
    parsed = urlsplit(uri)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise IQUnavailable("invalid_citation_source")
    return urlunsplit(("https", parsed.netloc, parsed.path, "", ""))


class IQGateway:
    """Guard, screen and durably record retrieval before returning any content."""

    def __init__(
        self,
        *,
        flags: FeatureFlags,
        providers: dict[IQProvider, IQRetriever],
        safety: IQSafety,
        evidence: IQEvidenceStore,
    ) -> None:
        self._flags = flags
        self._providers = dict(providers)
        self._safety = safety
        self._evidence = evidence

    def _guard(self, provider: IQProvider, req: IQRequest, ctx: IQCallContext) -> IQRetriever:
        flag = _FLAGS[provider]
        if not self._flags.values[flag]:
            raise IQDenied("denied_flag", "provider_disabled")
        adapter = self._providers.get(provider)
        if adapter is None or adapter.provider != provider:
            raise IQUnavailable("provider_not_configured")
        if adapter.boundary.rank > ctx.max_boundary.rank:
            raise IQDenied("denied_boundary", "corpus_boundary_exceeded")
        if adapter.boundary.rank >= 2 and not (
            ctx.allow_external_boundary and self._flags.allow_external_data_boundary
        ):
            raise IQDenied("denied_boundary", "external_boundary_not_approved")
        if provider == IQProvider.WEB_IQ and not self._flags.values["IQ_WEB_BOUNDARY_SIGNOFF"]:
            raise IQDenied("denied_boundary", "web_boundary_not_approved")
        if provider in {IQProvider.WORK_IQ, IQProvider.FABRIC_IQ}:
            signoff = "IQ_WORK_BOUNDARY_SIGNOFF" if provider == IQProvider.WORK_IQ else "IQ_FABRIC_BOUNDARY_SIGNOFF"
            if not self._flags.values[signoff]:
                raise IQDenied("denied_boundary", "provider_boundary_not_approved")
            if ctx.run_mode != RunMode.INTERACTIVE:
                raise IQDenied("denied_mode", "interactive_user_required")
            if not (ctx.principal_oid and ctx.principal_hash and ctx.user_assertion):
                raise IQDenied("denied_acl", "delegated_user_required")
        if req.scope != "public" and adapter.acl_mode in {
            AclMode.SERVICE_PUBLIC_CORPUS,
            AclMode.NONE_PUBLIC_WEB,
        }:
            raise IQDenied("denied_acl", "public_provider_for_protected_corpus")
        return adapter

    async def retrieve(self, provider: IQProvider, req: IQRequest, ctx: IQCallContext) -> IQResult:
        retrieval_id = str(uuid4())
        started = time.monotonic()
        event = {
            "schema_version": "iq.audit.v1",
            "retrieval_id": retrieval_id,
            "accelerator": ctx.accelerator,
            "session_id": ctx.session_id,
            "run_id": ctx.run_id,
            "tenant_id": ctx.tenant_id,
            "provider": provider.value,
            "backend": "unconfigured",
            "corpus": req.corpus,
            "outcome": "error",
            "denial_reason_code": "interrupted",
            "query_sha256": hashlib.sha256(req.query.encode("utf-8")).hexdigest(),
            "principal_hash": ctx.principal_hash,
            "delegated_scope": None,
            "run_mode": ctx.run_mode.value,
            "latency_ms": 0,
            "citation_ids": [],
            "flags_snapshot": {
                name: bool(self._flags.values[name])
                for name in (
                    *_FLAGS.values(),
                    "ALLOW_EXTERNAL_DATA_BOUNDARY",
                    "IQ_WEB_BOUNDARY_SIGNOFF",
                    "IQ_WORK_BOUNDARY_SIGNOFF",
                    "IQ_FABRIC_BOUNDARY_SIGNOFF",
                    "FOUNDRY_IQ_REQUIRE_USER_ACL",
                    "FEATURE_WORK_IQ_PREVIEW",
                    "IQ_M365_RETRIEVAL_ENABLED",
                )
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        async def record(outcome: str, reason: str | None = None) -> None:
            event["outcome"] = outcome
            event["denial_reason_code"] = reason
            event["latency_ms"] = round((time.monotonic() - started) * 1000)
            try:
                await self._evidence.write_audit(event.copy())
            except Exception as exc:
                raise IQUnavailable("audit_unavailable") from exc

        # A durable attempt record must exist before any safety service or provider is called.
        await record("error", "interrupted")
        try:
            adapter = self._guard(provider, req, ctx)
            event["backend"] = adapter.backend
            preflight = getattr(adapter, "preflight", None)
            if callable(preflight):
                preflight(req, ctx)
            approval_references = getattr(adapter, "approval_references", None)
            if approval_references:
                event["approval_references"] = approval_references
            redacted_query = await self._safety.redact(req.query)
            if not redacted_query.strip():
                raise IQDenied("denied_boundary", "query_redacted_empty")
            safe_req = req.model_copy(update={"query": redacted_query})
            sources = await adapter.retrieve(safe_req, ctx)
            event["delegated_scope"] = getattr(adapter, "delegated_scope", None)
            if len(sources) > req.top_k:
                raise IQUnavailable("provider_result_limit_exceeded")
            safe_texts = [await self._safety.redact(source.text) for source in sources]
            safe_titles = [
                await self._safety.redact(source.source_title) if source.source_title else None
                for source in sources
            ]
            if any(not text.strip() for text in safe_texts):
                raise IQUnavailable("redacted_source_empty")
            await self._safety.screen(
                redacted_query,
                [f"{title}\n{text}" if title else text for title, text in zip(safe_titles, safe_texts, strict=True)],
            )
            now = datetime.now(timezone.utc)
            citations: list[CitationRecord] = []
            passages: list[IQPassage] = []
            for source, text, title in zip(sources, safe_texts, safe_titles, strict=True):
                citation_id = str(uuid4())
                citation = CitationRecord(
                    citation_id=citation_id,
                    retrieval_id=retrieval_id,
                    accelerator=ctx.accelerator,
                    session_id=ctx.session_id,
                    run_id=ctx.run_id,
                    provider=provider,
                    backend=adapter.backend,
                    is_fallback=False,
                    source_uri=_public_source_uri(source.source_uri),
                    source_title=title,
                    document_id=source.document_id,
                    chunk_id=source.chunk_id,
                    locator=source.locator,
                    snippet_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    # Previews are deliberately omitted until retention and privacy policy are approved.
                    snippet_preview=None,
                    relevance_score=source.relevance_score,
                    retrieved_at=now,
                    acl_mode=adapter.acl_mode,
                    acl_enforced=adapter.acl_mode == AclMode.USER_ENFORCED,
                    data_boundary=adapter.boundary,
                    sensitivity="public" if req.scope == "public" else "restricted",
                    principal_hash=ctx.principal_hash if adapter.acl_mode == AclMode.USER_ENFORCED else None,
                    redaction_applied=True,
                    redaction_policy_version="managed-pii-v1",
                    kb_or_index=adapter.kb_or_index,
                    api_version=adapter.api_version,
                )
                citations.append(citation)
                passages.append(IQPassage(text=text, citation_id=citation_id))
            await self._evidence.write_citations(citations)
            event["citation_ids"] = [c.citation_id for c in citations]
            await record("allowed")
            warnings = (
                ["Fabric Data Agent output is generated; underlying source attribution is not independently verified."]
                if provider == IQProvider.FABRIC_IQ else []
            )
            if adapter.backend == "work-iq-mcp-retrieve-preview":
                warnings.append("Work IQ retrieval is preview and uses the separately approved WorkIQAgent.Ask scope.")
            if adapter.backend == "microsoft-365-copilot-retrieval-v1":
                warnings.append("Microsoft 365 Copilot Retrieval uses separately approved delegated Graph read scopes.")
            return IQResult(
                passages=passages, citations=citations, provider=provider, backend=adapter.backend, warnings=warnings
            )
        except IQDenied as exc:
            await record(exc.outcome, exc.reason_code)
            raise
        except IQUnavailable as exc:
            await record("error", exc.reason_code)
            raise
        except Exception as exc:
            await record("error", "retrieval_failed")
            raise IQUnavailable("retrieval_failed") from exc
