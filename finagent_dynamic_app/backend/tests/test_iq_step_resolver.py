"""Caller-bound IQ step tests; provider doubles are unit tests, not live evidence."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from accelerator_common.hitl.approvals import ApprovalActor
from accelerator_common.iq import AclMode, CitationRecord, DataBoundary, IQPassage, IQProvider, IQResult
from app.auth import get_authenticated_user_details
from app.infra.settings import Settings
from app.models.task_models import AgentType, HumanFeedback, PlanApprovalFeedback, Step, StepStatus, plan_approval_digest
from app.services import iq_step_resolver as resolver
from auth_test_utils import bearer_headers, configure_test_auth


@pytest.fixture
def caller(monkeypatch):
    configure_test_auth(monkeypatch)
    headers = bearer_headers("owner")
    details = get_authenticated_user_details(headers)
    actor = ApprovalActor(
        oid="owner", tenant_id=details["tenant_id"], identity_assurance="backend_validated_jwt",
        token_claims_sha256=details["token_claims_sha256"],
    )
    return actor, details["auth_token"]


def step(**updates):
    values = {
        "id": "step", "session_id": "session", "plan_id": "plan", "user_id": "owner",
        "action": "Find public filing", "agent": AgentType.SEC,
        "tools": ["iq_foundry_filings"], "parameters": {"ticker": "MSFT", "iq_topic": "risk_factors"},
    }
    return Step(**{**values, **updates})


def result():
    citation = CitationRecord(
        citation_id="c", retrieval_id="r", accelerator="finagent", session_id="session", run_id="step",
        provider=IQProvider.FOUNDRY_IQ, backend="test", is_fallback=False,
        source_uri="https://www.sec.gov/filing", snippet_sha256="a" * 64,
        retrieved_at=datetime.now(timezone.utc), acl_mode=AclMode.SERVICE_PUBLIC_CORPUS,
        acl_enforced=False, data_boundary=DataBoundary.AZURE_REGION_VNET,
        sensitivity="public", redaction_applied=True,
    )
    return IQResult(
        passages=[IQPassage(text="screened excerpt", citation_id="c")],
        citations=[citation], provider=IQProvider.FOUNDRY_IQ, backend="test",
    )


@pytest.mark.asyncio
async def test_resolver_revalidates_current_actor_and_uses_reviewed_fields(monkeypatch, caller):
    actor, assertion = caller
    captured = []

    async def execute(**kwargs):
        captured.append(kwargs)
        return result()

    monkeypatch.setattr(resolver, "execute_iq", execute)
    monkeypatch.setattr(resolver, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(resolver, "load_iq_flags_environment", lambda: {})
    synthesis = AsyncMock(return_value="A derived finding is supported by the filing [1].")
    monkeypatch.setattr(resolver, "_summarize_restricted", synthesis)
    response = await resolver.resolve_iq_step(step(), actor, assertion)
    assert response and "derived finding" in response.text
    assert "screened excerpt" not in response.text
    assert synthesis.await_args.args[2] == ["screened excerpt"]
    assert captured[0]["req"].query.endswith("MSFT.")
    assert captured[0]["req"].filters == {"ticker": "MSFT"}
    assert captured[0]["session_id"] == "session"
    assert assertion not in response.text and assertion not in repr(response.metadata)
    assert "principal_hash" not in repr(response.metadata)


@pytest.mark.asyncio
async def test_resolver_rejects_missing_mismatched_and_unreviewed_tools_before_retrieval(monkeypatch, caller):
    actor, assertion = caller
    invoked = []

    async def execute(**kwargs):
        invoked.append(True)
        return result()

    monkeypatch.setattr(resolver, "execute_iq", execute)
    for candidate, token in (
        (step(), None),
        (step(user_id="other"), assertion),
        (step(agent=AgentType.COMPANY), assertion),
        (step(tools=["iq_foundry_filings", "other"]), assertion),
        (step(parameters={"ticker": "MSFT", "iq_topic": "not-approved"}), assertion),
    ):
        with pytest.raises(resolver.IQStepUnavailable):
            await resolver.resolve_iq_step(candidate, actor, token)
    assert not invoked
    assert await resolver.resolve_iq_step(step(tools=["sec_filings"]), actor, assertion) is None


def test_private_workflow_questions_are_reviewed_tokens_not_persisted_free_text():
    work = step(
        agent=AgentType.COMPANY,
        tools=["iq_work_read"],
        parameters={"work_path": "/me/drive/items/doc123/content", "iq_question": "summarize"},
    )
    request = resolver._request(work, "iq_work_read")
    assert request.query == "Summarize the relevant information in the approved source."
    work.parameters["work_path"] = "https://tenant.sharepoint.com/sites/Research"
    retrieval = resolver._request(work, "iq_work_retrieve")
    assert retrieval.filters == {"work_url": work.parameters["work_path"]}
    graph_retrieval = resolver._request(work, "iq_m365_retrieve")
    assert graph_retrieval.filters == {"m365_url": work.parameters["work_path"]}
    work.parameters["iq_question"] = "arbitrary private text"
    with pytest.raises(resolver.IQStepUnavailable):
        resolver._request(work, "iq_work_read")


@pytest.mark.asyncio
async def test_durable_approved_step_invokes_real_resolver_without_persisting_assertion(monkeypatch, caller):
    from test_execution_integrity import _MemoryStore, _feedback, _orchestrator

    actor, assertion = caller
    store = _MemoryStore([StepStatus.PLANNED])
    approved_step = store.steps[0]
    approved_step.agent = AgentType.SEC
    approved_step.tools = ["iq_foundry_filings"]
    approved_step.parameters = {"ticker": "MSFT", "iq_topic": "risk_factors"}
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    await orchestrator.handle_plan_approval(
        PlanApprovalFeedback(
            plan_id=store.plan.id, session_id=store.plan.session_id, approved=True,
            approval_hash=plan_approval_digest(store.plan, store.steps),
        ),
        actor=actor,
    )
    monkeypatch.setattr(resolver, "execute_iq", AsyncMock(return_value=result()))
    monkeypatch.setattr(resolver, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(resolver, "load_iq_flags_environment", lambda: {})
    monkeypatch.setattr(
        resolver, "_summarize_restricted", AsyncMock(return_value="A derived finding is supported by the filing [1].")
    )
    response = await orchestrator.handle_step_approval(_feedback(approved_step), actor=actor, assertion=assertion)
    assert response.success and "derived finding" in response.result
    assert "screened excerpt" not in response.result
    assert assertion not in repr(orchestrator.approval_workflow.store.items)
    assert all(assertion not in repr(call.args[0].model_dump()) for call in store.add_message.await_args_list)


@pytest.mark.parametrize(
    "answer,question,passages",
    [
        ("A full sensitive source passage with several distinct words appears here [1].", "question",
         ["A full sensitive source passage with several distinct words appears here."]),
        ("This repeats alpha beta gamma delta epsilon zeta eta theta from the source [1].", "question",
         ["Original alpha beta gamma delta epsilon zeta eta theta source material."]),
        ("Leaked RAW_IQ_CANARY_0123456789ABCDEF1234567890 [1].", "question",
         ["The document contains RAW_IQ_CANARY_0123456789ABCDEF1234567890 as an internal marker."]),
        ("Revenue rose 12%. [1]", "question", ["Revenue rose 12%."]),
        ("Revenue rose 12 percent [1].", "question", ["Revenue rose 12%."]),
        ("Find public SEC filing passages about material risk factors for MSFT. [1]",
         "Find public SEC filing passages about material risk factors for MSFT.", ["Different source material."]),
    ],
)
def test_synthesis_rejects_verbatim_source_or_raw_query(answer, question, passages):
    with pytest.raises(resolver.IQStepUnavailable):
        resolver._reject_source_copy(answer, question, passages)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_kind", ["foundry", "web"])
@pytest.mark.parametrize("model_echo", ["derived", "long", "short"])
async def test_grounded_iq_canary_reaches_model_but_never_persistent_workflow_state(
    monkeypatch, caller, provider_kind, model_echo
):
    from agent_framework import AgentSession
    from pydantic import SecretStr
    from accelerator_common.iq import IQCallContext, IQGateway, RunMode
    from accelerator_common.iq.interfaces import SourcePassage
    from accelerator_common.persistence.checkpoint_store import CosmosCheckpointStorage
    from accelerator_common.settings.feature_flags import load_feature_flags
    from app.agents.base import SpecialistAgent
    from test_execution_integrity import _MemoryStore, _feedback, _orchestrator

    canary = "RAW_IQ_CANARY_0123456789ABCDEF1234567890"
    raw_source = (
        "Revenue rose 12%." if model_echo == "short"
        else f"{canary} The filing describes unusual supplier disruptions affecting the production network."
    )
    source_marker = raw_source if model_echo == "short" else canary
    captured_model_inputs, model_options = [], []
    events, citations = [], []
    selected_provider = IQProvider.FOUNDRY_IQ if provider_kind == "foundry" else IQProvider.WEB_IQ
    boundary = DataBoundary.AZURE_REGION_VNET if provider_kind == "foundry" else DataBoundary.PUBLIC_WEB_EXTERNAL

    class Evidence:
        async def write_audit(self, record):
            events.append(record)

        async def write_citations(self, items):
            citations.extend(item.model_dump(mode="json") for item in items)

    class Safety:
        async def redact(self, text):
            return text

        async def screen(self, _query, _passages):
            return None

    class Provider:
        provider = selected_provider
        backend = "unit-provider"
        acl_mode = AclMode.SERVICE_PUBLIC_CORPUS if provider_kind == "foundry" else AclMode.NONE_PUBLIC_WEB
        kb_or_index = "unit-index"
        api_version = "unit"

        async def retrieve(self, _request, _context):
            return [SourcePassage(text=raw_source, source_uri="https://www.sec.gov/filing", source_title="Filing")]

    class Model:
        def __init__(self, *_args, **_kwargs):
            model_options.append(_kwargs.get("default_options"))

        async def run(self, message):
            captured_model_inputs.append(message.text)
            return SimpleNamespace(
                text="Revenue rose 12 percent [1]." if model_echo == "short"
                else f"{raw_source} [1]" if model_echo == "long"
                else "The filing identifies a risk involving suppliers [1]."
            )

    safety = Safety()
    credential = SimpleNamespace(close=AsyncMock())
    client = SimpleNamespace(client=SimpleNamespace(close=AsyncMock()))
    settings = SimpleNamespace(
        apim_gateway_url="https://unit.invalid",
        iq_language_endpoint="https://unit.invalid",
        iq_content_safety_endpoint="https://unit.invalid",
        azure_client_id=None,
        azure_tenant_id="unit-tenant",
        model_synthesizer="unit-model",
        resolved_apim_audience_scope=lambda: "unit-scope",
    )
    actor, assertion = caller

    async def execute(**kwargs):
        ctx = IQCallContext(
            accelerator="finagent",
            session_id=kwargs["session_id"],
            run_id=kwargs["run_id"],
            run_mode=RunMode.INTERACTIVE,
            tenant_id=kwargs["tenant"],
            principal_oid=kwargs["oid"],
            principal_hash="a" * 64,
            user_assertion=SecretStr(kwargs["assertion"]),
            max_boundary=boundary,
            allow_external_boundary=provider_kind == "web",
        )
        provider = Provider()
        provider.boundary = boundary
        gateway = IQGateway(
            flags=load_feature_flags({
                "IQ_FOUNDRY_ENABLED": "true", "IQ_WEB_ENABLED": "true",
                "IQ_WEB_BOUNDARY_SIGNOFF": "true", "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
            }),
            providers={selected_provider: provider},
            safety=safety,
            evidence=Evidence(),
        )
        return await gateway.retrieve(selected_provider, kwargs["req"], ctx)

    monkeypatch.setattr(resolver, "execute_iq", execute)
    monkeypatch.setattr(resolver, "get_settings", lambda: settings)
    monkeypatch.setattr(resolver, "load_iq_flags_environment", lambda: {})
    monkeypatch.setattr(resolver, "ManagedIQSafety", lambda **_kwargs: safety)
    monkeypatch.setattr(resolver, "build_async_credential", lambda **_kwargs: credential)
    monkeypatch.setattr(resolver, "build_apim_openai_client", lambda **_kwargs: client)
    monkeypatch.setattr(resolver, "Agent", Model)

    store = _MemoryStore([StepStatus.PLANNED, StepStatus.PLANNED])
    approved_step = store.steps[0]
    approved_step.agent = AgentType.SEC if provider_kind == "foundry" else AgentType.COMPANY
    approved_step.order = 1
    approved_step.tools = ["iq_foundry_filings" if provider_kind == "foundry" else "iq_web_news"]
    approved_step.parameters = (
        {"ticker": "MSFT", "iq_topic": "risk_factors"} if provider_kind == "foundry" else {"ticker": "MSFT"}
    )
    report_step = store.steps[1]
    report_step.agent = AgentType.REPORT
    report_step.order = 2
    report_step.tools = ["document_generation"]
    report_step.dependencies = [approved_step.id]
    messages = []
    report_context = []

    async def add_message(message):
        messages.append(message)

    class Report(SpecialistAgent):
        def __init__(self):
            super().__init__(name="Report_Agent", description="Synthetic report specialist")

        async def _run_impl(self, messages=None, *, session=None, **kwargs):
            report_context.append((kwargs["context"], kwargs["session_id"]))
            session.state["provider"] = {"summary": "Derived native session text"}
            return self._create_response("Derived report with a citation [1]: https://www.sec.gov/filing")

    store.add_message = AsyncMock(side_effect=add_message)
    store.get_messages_by_plan = AsyncMock(side_effect=lambda _plan_id: messages)
    orchestrator = _orchestrator(store, require_plan=True)
    orchestrator.registered_agents[AgentType.REPORT.value] = Report()
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    await orchestrator.handle_plan_approval(
        PlanApprovalFeedback(
            plan_id=store.plan.id, session_id=store.plan.session_id, approved=True,
            approval_hash=plan_approval_digest(store.plan, store.steps),
        ),
        actor=actor,
    )
    response = await orchestrator.handle_step_approval(_feedback(approved_step), actor=actor, assertion=assertion)
    if model_echo != "derived":
        assert not response.success and approved_step.status == StepStatus.FAILED
        assert report_step.status == StepStatus.PLANNED and not report_context
    else:
        assert response.success and "risk involving suppliers [1]" in response.result
        assert "https://www.sec.gov/filing" in response.result
        report_response = await orchestrator.handle_step_approval(
            HumanFeedback(
                step_id=report_step.id, plan_id=store.plan.id, session_id=store.plan.session_id,
                approved=True, approval_hash=report_step.approval_hash,
            ),
            actor=actor,
            assertion=assertion,
        )
        assert report_response.success and "Derived report" in report_response.result
        assert "https://www.sec.gov/filing" in report_step.agent_reply
        assert report_context and "risk involving suppliers [1]" in repr(report_context)
        assert canary not in repr(report_context)
    assert captured_model_inputs and source_marker in captured_model_inputs[0]
    assert model_options and model_options[0]["store"] is False
    raw_query = (
        "Find public SEC filing passages about material risk factors for MSFT."
        if provider_kind == "foundry" else "Find recent public business news about MSFT."
    )
    persisted = [
        approved_step.model_dump(mode="json"),
        report_step.model_dump(mode="json"),
        *(call.args[0].model_dump(mode="json") for call in store.add_message.await_args_list),
        events,
        citations,
        [item for key, item in orchestrator.approval_workflow.store.items.items() if key[0] == "hitl_approval_audit"],
    ]
    assert citations and citations[0]["snippet_preview"] is None
    assert events[-1]["outcome"] == "allowed"
    for item in persisted:
        assert source_marker not in repr(item) and raw_query not in repr(item) and assertion not in repr(item)
    manifests = [
        item for item in orchestrator.approval_workflow.store.items.values()
        if item.get("kind") == "checkpoint_manifest"
    ]
    assert manifests
    checkpoint_states = []
    for chain_id, workflow_name in {(item["chain_id"], item["workflow_name"]) for item in manifests}:
        storage = CosmosCheckpointStorage(
            orchestrator.approval_workflow.store, "plan", chain_id=chain_id,
            agent_session=AgentSession(session_id="session"),
        )
        for checkpoint in await storage.list_checkpoints(workflow_name=workflow_name):
            state = repr(checkpoint.to_dict())
            checkpoint_states.append(state)
            assert source_marker not in state and raw_query not in state and assertion not in state
    if model_echo == "derived":
        assert any("Derived native session text" in state for state in checkpoint_states)
