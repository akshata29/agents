"""Unit tests for IQ policy, provenance and real-provider adapters."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from accelerator_common.iq import (
    AclMode,
    DataBoundary,
    IQCallContext,
    IQDenied,
    IQGateway,
    IQProvider,
    IQRequest,
    IQUnavailable,
    RunMode,
)
from accelerator_common.iq.fabric_iq import FabricIQAdapter
from accelerator_common.iq.foundry_iq import FoundryIQAdapter
from accelerator_common.iq.interfaces import SourcePassage
from accelerator_common.iq.safety import ManagedIQSafety
from accelerator_common.iq.web_iq import WebIQAdapter
from accelerator_common.iq.work_iq_retrieval import WorkIQRetrievalAdapter
from accelerator_common.settings.feature_flags import load_feature_flags


class Evidence:
    def __init__(self, *, fail_audit: bool = False, fail_citations: bool = False):
        self.events = []
        self.citations = []
        self.fail_audit = fail_audit
        self.fail_citations = fail_citations

    async def write_audit(self, record):
        if self.fail_audit:
            raise RuntimeError("unavailable")
        self.events.append(record)

    async def write_citations(self, citations):
        if self.fail_citations:
            raise RuntimeError("unavailable")
        self.citations.extend(citations)


class Safety:
    def __init__(self, *, attack: bool = False):
        self.redactions = []
        self.attack = attack

    async def redact(self, text):
        self.redactions.append(text)
        return text.replace("private-name", "[redacted]")

    async def screen(self, query, passages):
        if self.attack:
            raise IQDenied("denied_boundary", "prompt_attack_detected")


class Provider:
    provider = IQProvider.FOUNDRY_IQ
    backend = "actual-provider-contract"
    boundary = DataBoundary.AZURE_REGION_VNET
    acl_mode = AclMode.SERVICE_PUBLIC_CORPUS
    kb_or_index = "public-kb"
    api_version = "2026-10-01"

    def __init__(self):
        self.calls = []

    async def retrieve(self, req, ctx):
        self.calls.append(req.query)
        return [
            SourcePassage(
                text="A public excerpt mentioning private-name.",
                source_title="public filing",
                source_uri="https://www.sec.gov/filing?token=not-real",
            )
        ]


def context(*, scope=DataBoundary.AZURE_REGION_VNET):
    return IQCallContext(
        accelerator="finagent",
        session_id="session",
        run_id="run",
        run_mode=RunMode.INTERACTIVE,
        tenant_id="tenant",
        principal_oid="user",
        principal_hash="a" * 64,
        max_boundary=scope,
        allow_external_boundary=False,
    )


def request(*, scope="public"):
    return IQRequest(query="private-name filing", corpus="finagent.public_filings", scope=scope)


def gateway(provider, safety, evidence, env=None):
    return IQGateway(
        flags=load_feature_flags(env or {}),
        providers={provider.provider: provider},
        safety=safety,
        evidence=evidence,
    )


@pytest.mark.asyncio
async def test_disabled_and_protected_access_are_audited_without_calling_provider():
    provider, safety, evidence = Provider(), Safety(), Evidence()
    with pytest.raises(IQDenied, match="provider_disabled"):
        await gateway(provider, safety, evidence).retrieve(provider.provider, request(), context())
    assert evidence.events[-1]["outcome"] == "denied_flag"
    assert not provider.calls and not safety.redactions
    assert "private-name" not in repr(evidence.events)

    with pytest.raises(IQDenied, match="public_provider_for_protected_corpus"):
        await gateway(provider, safety, evidence, {"IQ_FOUNDRY_ENABLED": "true"}).retrieve(
            provider.provider, request(scope="tenant"), context()
        )
    assert evidence.events[-1]["outcome"] == "denied_acl"
    assert not provider.calls


@pytest.mark.asyncio
async def test_public_retrieval_redacts_screens_and_persists_provenance_before_return():
    provider, safety, evidence = Provider(), Safety(), Evidence()
    result = await gateway(provider, safety, evidence, {"IQ_FOUNDRY_ENABLED": "true"}).retrieve(
        provider.provider, request(), context()
    )
    assert provider.calls == ["[redacted] filing"]
    assert result.passages[0].text == "A public excerpt mentioning [redacted]."
    assert result.citations == evidence.citations
    assert result.citations[0].source_uri == "https://www.sec.gov/filing"
    assert result.citations[0].snippet_preview is None
    assert evidence.events[0]["denial_reason_code"] == "interrupted"
    assert evidence.events[-1]["outcome"] == "allowed"
    assert evidence.events[-1]["tenant_id"] == "tenant"
    assert evidence.events[-1]["run_id"] == "run"
    assert evidence.events[-1]["delegated_scope"] is None
    assert "private-name" not in repr(evidence.events)


@pytest.mark.asyncio
async def test_audit_or_citation_failure_and_screening_attack_never_return_content():
    provider, safety = Provider(), Safety()
    with pytest.raises(IQUnavailable, match="audit_unavailable"):
        await gateway(provider, safety, Evidence(fail_audit=True), {"IQ_FOUNDRY_ENABLED": "true"}).retrieve(
            provider.provider, request(), context()
        )
    assert not provider.calls and not safety.redactions

    evidence = Evidence(fail_citations=True)
    with pytest.raises(IQUnavailable, match="retrieval_failed"):
        await gateway(provider, safety, evidence, {"IQ_FOUNDRY_ENABLED": "true"}).retrieve(
            provider.provider, request(), context()
        )
    assert evidence.events[-1]["outcome"] == "error"

    evidence = Evidence()
    with pytest.raises(IQDenied, match="prompt_attack_detected"):
        await gateway(provider, Safety(attack=True), evidence, {"IQ_FOUNDRY_ENABLED": "true"}).retrieve(
            provider.provider, request(), context()
        )
    assert not evidence.citations and evidence.events[-1]["outcome"] == "denied_boundary"


@pytest.mark.asyncio
async def test_web_requires_explicit_boundary_approval_even_in_local_profile():
    provider = Provider()
    provider.provider = IQProvider.WEB_IQ
    provider.boundary = DataBoundary.PUBLIC_WEB_EXTERNAL
    provider.acl_mode = AclMode.NONE_PUBLIC_WEB
    evidence = Evidence()
    with pytest.raises(IQDenied, match="web_boundary_not_approved"):
        await gateway(
            provider, Safety(), evidence, {"ACCEL_PROFILE": "local", "IQ_WEB_ENABLED": "true"}
        ).retrieve(
            IQProvider.WEB_IQ,
            request(),
            context(scope=DataBoundary.PUBLIC_WEB_EXTERNAL).model_copy(update={"allow_external_boundary": True}),
        )
    assert not provider.calls and evidence.events[-1]["outcome"] == "denied_boundary"


@pytest.mark.asyncio
async def test_work_retrieval_preview_guard_precedes_pii_service_and_token_exchange():
    scope = "https://tenant.sharepoint.com/sites/Research"
    broker = SimpleNamespace(get_token=None)
    adapter = WorkIQRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, preview_enabled=True,
        preview_acceptance_id="preview-approved", privilege_exception_id=None,
    )
    safety, evidence = Safety(), Evidence()
    ctx = context(scope=DataBoundary.M365_BOUNDARY).model_copy(update={
        "allow_external_boundary": True, "user_assertion": SecretStr("unit-token"),
    })
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"work_url": scope})
    flags = {
        "IQ_WORK_ENABLED": "true", "IQ_WORK_BOUNDARY_SIGNOFF": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true", "FEATURE_WORK_IQ_PREVIEW": "true",
    }
    with pytest.raises(IQDenied, match="work_retrieval_approval_required"):
        await gateway(adapter, safety, evidence, flags).retrieve(IQProvider.WORK_IQ, req, ctx)
    assert not safety.redactions
    assert evidence.events[-1]["outcome"] == "denied_flag"
    assert evidence.events[-1]["backend"] == "work-iq-mcp-retrieve-preview"


@pytest.mark.asyncio
async def test_fabric_source_gate_precedes_pii_and_token_even_when_feature_flags_are_enabled():
    broker = SimpleNamespace(get_token=AsyncMock())
    workspace = "11111111-1111-1111-1111-111111111111"
    adapter = FabricIQAdapter(
        token_broker=broker, workspace_id=workspace, agent_id="22222222-2222-2222-2222-222222222222",
        approved_workspace_id=workspace, approved_model_id="33333333-3333-3333-3333-333333333333",
        tool_name="approved_tool", question_argument="question",
    )
    safety, evidence = Safety(), Evidence()
    ctx = context(scope=DataBoundary.FABRIC_BOUNDARY_MAY_EXIT).model_copy(update={
        "allow_external_boundary": True, "user_assertion": SecretStr("unit-token"),
    })
    req = IQRequest(query="private-query-canary", corpus="finagent.fabric_data_agent", scope="session")
    flags = {
        "IQ_FABRIC_ENABLED": "true", "IQ_FABRIC_BOUNDARY_SIGNOFF": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    }
    with pytest.raises(IQDenied, match="fabric_published_source_binding_unverified"):
        await gateway(adapter, safety, evidence, flags).retrieve(IQProvider.FABRIC_IQ, req, ctx)
    assert not safety.redactions
    broker.get_token.assert_not_awaited()
    assert evidence.events[-1]["outcome"] == "denied_acl"
    assert evidence.events[-1]["backend"] == "fabric-data-agent-mcp"
    assert evidence.events[-1]["denial_reason_code"] == "fabric_published_source_binding_unverified"
    assert "private-query-canary" not in repr(evidence.events)
    assert "unit-token" not in repr(evidence.events)


@pytest.mark.asyncio
async def test_absent_adapter_is_audited_as_unconfigured_without_processing_input():
    safety, evidence = Safety(), Evidence()
    ctx = context(scope=DataBoundary.FABRIC_BOUNDARY_MAY_EXIT).model_copy(update={
        "allow_external_boundary": True, "user_assertion": SecretStr("unit-token"),
    })
    req = IQRequest(query="private-query-canary", corpus="finagent.fabric_data_agent", scope="session")
    flags = load_feature_flags({
        "IQ_FABRIC_ENABLED": "true", "IQ_FABRIC_BOUNDARY_SIGNOFF": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    })
    instance = IQGateway(flags=flags, providers={}, safety=safety, evidence=evidence)
    with pytest.raises(IQUnavailable, match="provider_not_configured"):
        await instance.retrieve(IQProvider.FABRIC_IQ, req, ctx)
    assert not safety.redactions
    assert evidence.events[-1]["outcome"] == "error"
    assert evidence.events[-1]["backend"] == "unconfigured"
    assert evidence.events[-1]["denial_reason_code"] == "provider_not_configured"
    assert "private-query-canary" not in repr(evidence.events)
    assert "unit-token" not in repr(evidence.events)


@pytest.mark.asyncio
async def test_native_search_requires_acl_guard_and_reads_actual_reference_fields(monkeypatch):
    calls = []

    class Client:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def retrieve(self, retrieval):
            calls.append(dict(retrieval))
            return SimpleNamespace(
                references=[
                    SimpleNamespace(
                        source_data={
                            "content": "actual reference content", "title": "filing",
                            "source_uri": "https://www.sec.gov/Archives/filing",
                            "ticker": "MSFT",
                        },
                        citation_url="https://example.search.windows.net/indexes/filings/docs/filing-id",
                        doc_key="filing-id",
                        reranker_score=1.5,
                        activity_source=7,
                    )
                ],
                response=[],
                activity=[SimpleNamespace(id=7, knowledge_source_name="filings-source")],
            )

    class IndexClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get_knowledge_base(self, name):
            return SimpleNamespace(knowledge_sources=[SimpleNamespace(name="filings-source")])

        async def get_knowledge_source(self, name):
            return SimpleNamespace(kind="searchIndex")

    monkeypatch.setattr("azure.search.documents.knowledgebases.aio.KnowledgeBaseRetrievalClient", Client)
    monkeypatch.setattr("azure.search.documents.indexes.aio.SearchIndexClient", IndexClient)
    credential = SimpleNamespace(get_token=lambda *args: None)
    config = dict(
        endpoint="https://example.search.windows.net",
        knowledge_base="public-kb",
        knowledge_source="filings-source",
        credential=credential,
    )
    with pytest.raises(IQDenied, match="search_delegation_not_verified"):
        await FoundryIQAdapter(**config).retrieve(request(), context())
    assert not calls
    adapter = FoundryIQAdapter(**config, require_user_acl=False)
    msft = request().model_copy(update={"filters": {"ticker": "MSFT"}})
    records = await adapter.retrieve(msft, context())
    assert records[0].text == "actual reference content"
    assert records[0].source_uri == "https://www.sec.gov/Archives/filing"
    assert calls[1]["outputMode"] == "extractiveData"
    assert calls[1]["knowledgeSourceParams"][0]["includeReferenceSourceData"] is True
    assert calls[1]["knowledgeSourceParams"][0]["filterAddOn"] == "ticker eq 'MSFT'"
    with pytest.raises(IQUnavailable, match="foundry_iq_ticker_mismatch"):
        await adapter.retrieve(msft.model_copy(update={"filters": {"ticker": "AAPL"}}), context())
    for filters in ({}, {"ticker": "MSFT' or 1 eq 1"}, {"ticker": "MSFT", "extra": "value"}):
        with pytest.raises(IQDenied, match="unsupported_search_options"):
            await adapter.retrieve(msft.model_copy(update={"filters": filters}), context())


@pytest.mark.asyncio
async def test_web_search_requires_real_tool_results_not_generated_answer():
    class Responses:
        def __init__(self, output):
            self.output = output
            self.options = None

        async def create(self, **kwargs):
            self.options = kwargs
            return SimpleNamespace(output=self.output)

    responses = Responses([{"type": "message", "content": "generated answer"}])
    adapter = WebIQAdapter(client=SimpleNamespace(responses=responses), model="configured-model")
    with pytest.raises(IQUnavailable, match="web_search_not_executed"):
        await adapter.retrieve(request(), context())
    responses.output = [{
        "type": "web_search_call",
        "status": "completed",
        "results": [{"url": "https://example.org/article", "title": "Article", "snippet": "Source excerpt."}],
    }]
    result = await adapter.retrieve(request(), context())
    assert result[0].text == "Source excerpt."
    assert responses.options["include"] == ["web_search_call.results"]
    assert responses.options["store"] is False


@pytest.mark.asyncio
async def test_managed_safety_fails_closed_on_partial_or_malformed_service_output(monkeypatch):
    credential = SimpleNamespace(get_token=lambda *args: None)
    safety = ManagedIQSafety(
        language_endpoint="https://language.cognitiveservices.azure.com",
        safety_endpoint="https://safety.cognitiveservices.azure.com",
        credential=credential,
    )

    async def incomplete(*args):
        return {"results": {"documents": [{"id": "1", "warnings": ["truncated"], "redactedText": "partial"}]}}

    monkeypatch.setattr(safety, "_post", incomplete)
    with pytest.raises(IQUnavailable, match="pii_redaction_failed"):
        await safety.redact("input")

    async def missing_verdict(*args):
        return {"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": []}

    monkeypatch.setattr(safety, "_post", missing_verdict)
    with pytest.raises(IQUnavailable, match="prompt_shield_failed"):
        await safety.screen("query", ["document"])


@pytest.mark.asyncio
async def test_prompt_shields_batches_without_dropping_documents(monkeypatch):
    safety = ManagedIQSafety(
        language_endpoint="https://language.cognitiveservices.azure.com",
        safety_endpoint="https://safety.cognitiveservices.azure.com",
        credential=SimpleNamespace(get_token=lambda *args: None),
    )
    seen = []

    async def screen(_url, payload):
        seen.append(payload["documents"])
        return {
            "userPromptAnalysis": {"attackDetected": False},
            "documentsAnalysis": [{"attackDetected": False} for _ in payload["documents"]],
        }

    monkeypatch.setattr(safety, "_post", screen)
    docs = [str(index) * 3500 for index in range(5)]
    await safety.screen("query", docs)
    assert [len(batch) for batch in seen] == [2, 2, 1]
    assert [item for batch in seen for item in batch] == docs
