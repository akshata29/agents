"""Work IQ preview approval-boundary tests; all approvals and services are test doubles."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.infra.settings import Settings
from app.maf.planning import PlanParsingError, PlanStep
from app.models.task_models import AgentType, InputTask, StepStatus
from app.services import iq_step_resolver
from app.services.task_orchestrator import ApprovalMismatchError, TaskOrchestrator
from durable_test_utils import actor, approval_service
from test_execution_integrity import _MemoryStore, _approve_plan_for_test, _feedback

_SCOPE = "https://tenant.example.sharepoint.com/sites/Research"
_FLAGS = {
    "IQ_WORK_ENABLED": "true",
    "IQ_WORK_BOUNDARY_SIGNOFF": "true",
    "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    "FEATURE_WORK_IQ_PREVIEW": "true",
}
_SETTINGS = {
    "IQ_WORK_RETRIEVAL_SCOPE_URL": _SCOPE,
    "IQ_WORK_RETRIEVAL_PREVIEW_ACCEPTANCE_ID": "test-preview-acceptance",
    "IQ_WORK_RETRIEVAL_EXCEPTION_ID": "test-privilege-exception",
}
_M365_FLAGS = {
    "IQ_WORK_ENABLED": "true",
    "IQ_WORK_BOUNDARY_SIGNOFF": "true",
    "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    "IQ_M365_RETRIEVAL_ENABLED": "true",
}
_M365_SETTINGS = {
    "IQ_M365_RETRIEVAL_SCOPE_URL": _SCOPE,
    "IQ_M365_RETRIEVAL_CONSENT_REF": "test-existing-consent-reference",
    "IQ_M365_RETRIEVAL_APPROVED_DOCUMENTS": json.dumps([
        {"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"},
    ]),
}


def _orchestrator(monkeypatch, *, disabled_flag=None, missing_setting=None, store=None):
    for key, value in _FLAGS.items():
        monkeypatch.setenv(key, "false" if key == disabled_flag else value)
    config = dict(_SETTINGS)
    if missing_setting:
        config[missing_setting] = ""
    return TaskOrchestrator(
        Settings(_env_file=None, REQUIRE_PLAN_APPROVAL=True, **config),
        cosmos_store=store or _MemoryStore([]),
        approval_workflow=approval_service(),
    )


def _step(path=_SCOPE, question="summarize"):
    return PlanStep(
        1, "Retrieve the explicitly selected Work source", AgentType.COMPANY.value, "iq_work_retrieve",
        {"work_path": path, "iq_question": question},
    )


def _m365_orchestrator(monkeypatch, *, disabled_flag=None, missing_setting=None, store=None):
    for key, value in _M365_FLAGS.items():
        monkeypatch.setenv(key, "false" if key == disabled_flag else value)
    config = dict(_M365_SETTINGS)
    if missing_setting:
        config[missing_setting] = ""
    return TaskOrchestrator(
        Settings(_env_file=None, REQUIRE_PLAN_APPROVAL=True, **config),
        cosmos_store=store or _MemoryStore([]),
        approval_workflow=approval_service(),
    )


def _m365_step(path=_SCOPE, question="summarize"):
    return PlanStep(
        1, "Retrieve the explicitly selected Microsoft 365 source", AgentType.COMPANY.value, "iq_m365_retrieve",
        {"work_path": path, "iq_question": question},
    )


@pytest.mark.parametrize("disabled_flag", list(_FLAGS))
def test_preview_is_not_advertised_without_every_required_flag(monkeypatch, disabled_flag):
    orchestrator = _orchestrator(monkeypatch, disabled_flag=disabled_flag)
    assert "iq_work_retrieve" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]
    with pytest.raises(PlanParsingError):
        orchestrator._convert_plan_steps_to_models(
            [_step()], input_task=InputTask(description=f"Summarize {_SCOPE}"),
            session_id="session", user_id="owner", ticker=None,
        )


@pytest.mark.parametrize("missing_setting", list(_SETTINGS))
def test_preview_is_not_advertised_without_approved_configuration(monkeypatch, missing_setting):
    orchestrator = _orchestrator(monkeypatch, missing_setting=missing_setting)
    assert "iq_work_retrieve" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]


def test_native_retrieval_requires_exact_reviewed_scope_and_question(monkeypatch):
    orchestrator = _orchestrator(monkeypatch)
    assert "iq_work_retrieve" in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]
    assert any(
        "iq_work_read" in item and "Graph" in item and "not native" in item
        for item in orchestrator.available_agents[AgentType.COMPANY.value]["tools_detailed"]
    )
    plan, steps = orchestrator._convert_plan_steps_to_models(
        [_step()], input_task=InputTask(description=f"Summarize {_SCOPE}"),
        session_id="session", user_id="owner", ticker=None,
    )
    assert steps[0].tools == ["iq_work_retrieve"]
    assert steps[0].parameters == {"work_path": _SCOPE, "iq_question": "summarize"}
    reviewed = steps[0].approval_hash
    steps[0].parameters["iq_question"] = "key_risks"
    assert steps[0].approval_hash != reviewed
    with pytest.raises(PlanParsingError, match="explicitly supplied"):
        orchestrator._convert_plan_steps_to_models(
            [_step()], input_task=InputTask(description="Summarize my files"),
            session_id="session", user_id="owner", ticker=None,
        )
    with pytest.raises(PlanParsingError, match="configured approved scope"):
        orchestrator._convert_plan_steps_to_models(
            [_step(f"{_SCOPE}/other")], input_task=InputTask(description=f"Summarize {_SCOPE}/other"),
            session_id="session", user_id="owner", ticker=None,
        )
    with pytest.raises(PlanParsingError, match="question token"):
        orchestrator._convert_plan_steps_to_models(
            [_step(question="unreviewed free text")], input_task=InputTask(description=f"Summarize {_SCOPE}"),
            session_id="session", user_id="owner", ticker=None,
        )


@pytest.mark.asyncio
async def test_revoked_preview_is_rejected_before_step_audit_or_execution(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.COMPANY
    step.tools = ["iq_work_retrieve"]
    step.parameters = {"work_path": _SCOPE, "iq_question": "summarize"}
    orchestrator = _orchestrator(monkeypatch, store=store)
    await _approve_plan_for_test(orchestrator, store)
    resolver = AsyncMock()
    monkeypatch.setattr(iq_step_resolver, "resolve_iq_step", resolver)
    monkeypatch.setenv("FEATURE_WORK_IQ_PREVIEW", "false")
    with pytest.raises(ApprovalMismatchError, match="not approved"):
        await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion="test-only-assertion")
    resolver.assert_not_awaited()
    assert await orchestrator.approval_workflow.get_record(
        run_id="plan", session_id="session", kind="step_approval",
        target=step.id, payload_sha256=step.approval_hash,
    ) is None


@pytest.mark.asyncio
async def test_native_tool_runs_only_after_audit_with_request_local_assertion(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.COMPANY
    step.tools = ["iq_work_retrieve"]
    step.parameters = {"work_path": _SCOPE, "iq_question": "summarize"}
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(monkeypatch, store=store)
    await _approve_plan_for_test(orchestrator, store)
    binding = orchestrator.approval_workflow._binding(
        run_id="plan", session_id="session", kind="step_approval",
        target=step.id, payload_sha256=step.approval_hash,
    )
    storage = await orchestrator.approval_workflow._storage(binding)
    checkpoint = await storage.get_resumable(workflow_name="finagent-approval-v1")
    assert "decision" in checkpoint.pending_request_info_events
    assert checkpoint.metadata["agent_session_id"] == "session"
    assertion = "test-only-delegated-assertion-canary"

    async def resolve(reviewed_step, reviewed_actor, request_assertion):
        assert reviewed_step.tools == ["iq_work_retrieve"]
        assert reviewed_actor.oid == "owner" and request_assertion == assertion
        record = await orchestrator.approval_workflow.get_record(
            run_id="plan", session_id="session", kind="step_approval",
            target=step.id, payload_sha256=step.approval_hash,
        )
        assert record and record.decision == "approved"
        return SimpleNamespace(text="synthetic unit-test result", metadata={"source": "unit"})

    monkeypatch.setattr(iq_step_resolver, "resolve_iq_step", resolve)
    result = await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion=assertion)
    assert result.success
    assert assertion not in repr(orchestrator.approval_workflow.store.items)
    assert all(assertion not in repr(call.args[0].model_dump()) for call in store.add_message.await_args_list)


@pytest.mark.asyncio
async def test_native_tool_rejects_another_user_before_audit(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.COMPANY
    step.tools = ["iq_work_retrieve"]
    step.parameters = {"work_path": _SCOPE, "iq_question": "summarize"}
    orchestrator = _orchestrator(monkeypatch, store=store)
    await _approve_plan_for_test(orchestrator, store)
    resolver = AsyncMock()
    monkeypatch.setattr(iq_step_resolver, "resolve_iq_step", resolver)
    with pytest.raises(ApprovalMismatchError, match="identity"):
        await orchestrator.handle_step_approval(_feedback(step), actor=actor("other"), assertion="test-only")
    resolver.assert_not_awaited()
    assert await orchestrator.approval_workflow.get_record(
        run_id="plan", session_id="session", kind="step_approval",
        target=step.id, payload_sha256=step.approval_hash,
    ) is None


@pytest.mark.parametrize("disabled_flag", list(_M365_FLAGS))
def test_m365_retrieval_is_not_advertised_without_every_required_flag(monkeypatch, disabled_flag):
    orchestrator = _m365_orchestrator(monkeypatch, disabled_flag=disabled_flag)
    assert "iq_m365_retrieve" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]
    with pytest.raises(PlanParsingError):
        orchestrator._convert_plan_steps_to_models(
            [_m365_step()], input_task=InputTask(description=f"Summarize {_SCOPE}"),
            session_id="session", user_id="owner", ticker=None,
        )


@pytest.mark.parametrize("missing_setting", list(_M365_SETTINGS))
def test_m365_retrieval_is_not_advertised_without_scope_and_consent_reference(monkeypatch, missing_setting):
    orchestrator = _m365_orchestrator(monkeypatch, missing_setting=missing_setting)
    assert "iq_m365_retrieve" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]


@pytest.mark.parametrize("bindings", ["[]", "not-json"])
def test_m365_retrieval_is_not_advertised_with_invalid_document_bindings(monkeypatch, bindings):
    for key, value in _M365_FLAGS.items():
        monkeypatch.setenv(key, value)
    config = {**_M365_SETTINGS, "IQ_M365_RETRIEVAL_APPROVED_DOCUMENTS": bindings}
    orchestrator = TaskOrchestrator(
        Settings(_env_file=None, REQUIRE_PLAN_APPROVAL=True, **config),
        cosmos_store=_MemoryStore([]), approval_workflow=approval_service(),
    )
    assert "iq_m365_retrieve" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]


def test_m365_retrieval_preserves_only_exact_reviewed_scope_and_question(monkeypatch):
    orchestrator = _m365_orchestrator(monkeypatch)
    assert "iq_m365_retrieve" in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]
    _, steps = orchestrator._convert_plan_steps_to_models(
        [_m365_step()], input_task=InputTask(description=f"Summarize {_SCOPE}"),
        session_id="session", user_id="owner", ticker=None,
    )
    assert steps[0].tools == ["iq_m365_retrieve"]
    assert steps[0].parameters == {"work_path": _SCOPE, "iq_question": "summarize"}
    reviewed = steps[0].approval_hash
    steps[0].parameters["iq_question"] = "key_risks"
    assert steps[0].approval_hash != reviewed
    with pytest.raises(PlanParsingError, match="explicitly supplied"):
        orchestrator._convert_plan_steps_to_models(
            [_m365_step()], input_task=InputTask(description="Summarize my files"),
            session_id="session", user_id="owner", ticker=None,
        )
    with pytest.raises(PlanParsingError, match="configured approved scope"):
        orchestrator._convert_plan_steps_to_models(
            [_m365_step(f"{_SCOPE}/other")], input_task=InputTask(description=f"Summarize {_SCOPE}/other"),
            session_id="session", user_id="owner", ticker=None,
        )
    with pytest.raises(PlanParsingError, match="question token"):
        orchestrator._convert_plan_steps_to_models(
            [_m365_step(question="unreviewed free text")], input_task=InputTask(description=f"Summarize {_SCOPE}"),
            session_id="session", user_id="owner", ticker=None,
        )


@pytest.mark.asyncio
async def test_m365_retrieval_revocation_blocks_audit_and_execution(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.COMPANY
    step.tools = ["iq_m365_retrieve"]
    step.parameters = {"work_path": _SCOPE, "iq_question": "summarize"}
    orchestrator = _m365_orchestrator(monkeypatch, store=store)
    await _approve_plan_for_test(orchestrator, store)
    resolver = AsyncMock()
    monkeypatch.setattr(iq_step_resolver, "resolve_iq_step", resolver)
    monkeypatch.setenv("IQ_M365_RETRIEVAL_ENABLED", "false")
    with pytest.raises(ApprovalMismatchError, match="not approved"):
        await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion="test-only")
    resolver.assert_not_awaited()
    assert await orchestrator.approval_workflow.get_record(
        run_id="plan", session_id="session", kind="step_approval",
        target=step.id, payload_sha256=step.approval_hash,
    ) is None


@pytest.mark.asyncio
async def test_m365_retrieval_uses_distinct_audited_runtime_hook(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.COMPANY
    step.tools = ["iq_m365_retrieve"]
    step.parameters = {"work_path": _SCOPE, "iq_question": "summarize"}
    store.add_message = AsyncMock()
    orchestrator = _m365_orchestrator(monkeypatch, store=store)
    await _approve_plan_for_test(orchestrator, store)
    assertion = "test-only-m365-assertion-canary"

    async def resolve(reviewed_step, reviewed_actor, request_assertion):
        assert reviewed_step.tools == ["iq_m365_retrieve"]
        assert reviewed_actor.oid == "owner" and request_assertion == assertion
        record = await orchestrator.approval_workflow.get_record(
            run_id="plan", session_id="session", kind="step_approval",
            target=step.id, payload_sha256=step.approval_hash,
        )
        assert record and record.decision == "approved"
        return SimpleNamespace(text="synthetic unit-test result", metadata={"source": "unit"})

    monkeypatch.setattr(iq_step_resolver, "resolve_iq_step", resolve)
    result = await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion=assertion)
    assert result.success
    assert assertion not in repr(orchestrator.approval_workflow.store.items)
    assert all(assertion not in repr(call.args[0].model_dump()) for call in store.add_message.await_args_list)
