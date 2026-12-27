import asyncio
import importlib
import io
import logging
import sys
import types
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from app.infra.settings import Settings
from app.models.task_models import (
    ActionResponse,
    AgentType,
    PlanStatus,
    PlanWithSteps,
    Step,
    StepStatus,
)
from m365.host.adapters import (
    ActivityEmitter,
    ApprovalRequiredError,
    PlannerRunnerAdapter,
    SessionOwnershipError,
    StepApproval,
    dev_auto_approve_enabled,
    host_env_is_local,
)


class _RecorderEmitter(ActivityEmitter):
    def __init__(self) -> None:
        self.events: List[tuple[str, Dict[str, Any]]] = []

    async def send(self, name: str, payload: Dict[str, Any]) -> None:
        self.events.append((name, payload))


@dataclass
class _FakeCosmosStore:
    def __init__(self) -> None:
        self.updated_steps: List[str] = []

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def add_plan(self, plan) -> None:  # pragma: no cover - unused in test
        return None

    async def add_step(self, step) -> None:  # pragma: no cover - unused in test
        return None

    async def update_step(self, step: Step) -> None:
        self.updated_steps.append(step.id)


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.cosmos = _FakeCosmosStore()
        self._plan: Optional[PlanWithSteps] = None
        self._initialized = False

    async def initialize(self) -> None:
        self._initialized = True

    async def shutdown(self) -> None:  # pragma: no cover - not exercised in test
        return None

    async def create_plan_from_objective(self, task) -> Any:
        plan_id = "plan-test"
        session_id = "session-test"
        user_id = task.user_id or "user-test"
        steps = [
            Step(
                id="step-1",
                plan_id=plan_id,
                session_id=session_id,
                user_id=user_id,
                action="Collect company fundamentals",
                agent=AgentType.COMPANY,
                status=StepStatus.PLANNED,
                order=1,
            ),
            Step(
                id="step-2",
                plan_id=plan_id,
                session_id=session_id,
                user_id=user_id,
                action="Summarize findings",
                agent=AgentType.SUMMARIZER,
                status=StepStatus.PLANNED,
                order=2,
            ),
        ]
        plan = PlanWithSteps(
            id=plan_id,
            session_id=session_id,
            user_id=user_id,
            initial_goal=task.description,
            summary=None,
            overall_status=PlanStatus.IN_PROGRESS,
            human_clarification_request=None,
            human_clarification_response=None,
            total_steps=len(steps),
            completed_steps=0,
            failed_steps=0,
            timestamp=steps[0].timestamp,
            ticker=None,
            scope=None,
            steps=steps,
            steps_requiring_approval=0,
            completed=0,
        )
        self._plan = plan
        return plan

    async def get_plan_with_steps(self, plan_id: str, session_id: str):
        if not self._plan or self._plan.id != plan_id:
            return None

        return PlanWithSteps(
            id=self._plan.id,
            session_id=self._plan.session_id,
            user_id=self._plan.user_id,
            initial_goal=self._plan.initial_goal,
            summary=None,
            overall_status=PlanStatus.IN_PROGRESS,
            human_clarification_request=None,
            human_clarification_response=None,
            total_steps=len(self._plan.steps),
            completed_steps=sum(1 for step in self._plan.steps if step.status == StepStatus.COMPLETED),
            failed_steps=sum(1 for step in self._plan.steps if step.status == StepStatus.FAILED),
            timestamp=self._plan.timestamp,
            ticker=None,
            scope=None,
            steps=self._plan.steps,
            steps_requiring_approval=0,
            completed=sum(1 for step in self._plan.steps if step.status == StepStatus.COMPLETED),
        )

    async def handle_step_approval(self, feedback) -> ActionResponse:
        assert self._plan is not None
        step = next(step for step in self._plan.steps if step.id == feedback.step_id)
        step.status = StepStatus.COMPLETED
        await self.cosmos.update_step(step)
        return ActionResponse(
            step_id=step.id,
            plan_id=feedback.plan_id,
            session_id=feedback.session_id,
            success=True,
            result=f"Executed {step.action}",
            metadata={"agent": step.agent.value},
        )


@pytest.fixture
def dev_auto_approve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("M365_HOST_ENV", "local")
    monkeypatch.setenv("M365_ALLOW_DEV_AUTO_APPROVE", "true")


@pytest.mark.asyncio
async def test_planner_runner_adapter_emits_ordered_activities(dev_auto_approve: None) -> None:
    orchestrator = _FakeOrchestrator()
    adapter = PlannerRunnerAdapter(settings=Settings(), orchestrator=orchestrator)

    emitter = _RecorderEmitter()
    plan = await adapter.create_plan(objective="Research MSFT", user_id="user-123", emitter=emitter)

    assert emitter.events[0][0] == "plan.created"
    assert emitter.events[0][1]["planId"] == plan.id

    emitter.events.clear()

    await adapter.run_plan(
        plan_id=plan.id,
        session_id=plan.session_id,
        user_id="user-123",
        emitter=emitter,
    )

    expected_names = [
        "exec.step.started",
        "exec.step.output",
        "exec.step.completed",
        "exec.step.started",
        "exec.step.output",
        "exec.step.completed",
        "exec.completed",
    ]
    assert [name for name, _ in emitter.events] == expected_names

    assert orchestrator.cosmos.updated_steps == ["step-1", "step-2"]
    assert all(step.status == StepStatus.COMPLETED for step in orchestrator._plan.steps)


# --------------------------------------------------------------------------------------
# P00-T04 hotfix: logging (stdlib `extra`), fail-closed approval, ownership
# --------------------------------------------------------------------------------------


async def _created(orchestrator: "_FakeOrchestrator", user_id: str = "user-123"):
    adapter = PlannerRunnerAdapter(settings=Settings(), orchestrator=orchestrator)
    emitter = _RecorderEmitter()
    plan = await adapter.create_plan(objective="Research MSFT", user_id=user_id, emitter=emitter)
    emitter.events.clear()
    return adapter, emitter, plan


@pytest.mark.asyncio
async def test_logging_sites_do_not_crash_and_carry_extra_fields(
    dev_auto_approve: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The structlog-style kwargs used to raise TypeError inside stdlib Logger._log."""
    caplog.set_level(logging.INFO, logger="m365.host.adapters")
    adapter, emitter, plan = await _created(_FakeOrchestrator())
    await adapter.run_plan(plan_id=plan.id, session_id=plan.session_id, user_id="user-123", emitter=emitter)

    by_msg = {r.getMessage(): r for r in caplog.records}
    created = by_msg["Plan created for Microsoft 365 request"]
    assert (created.plan_id, created.session_id, created.steps) == ("plan-test", "session-test", 2)
    executing = [r for r in caplog.records if r.getMessage() == "Executing plan step for Microsoft 365 host"]
    assert {r.step_id for r in executing} == {"step-1", "step-2"}
    assert all(r.approval_source == "dev_auto_approve" for r in executing)


@pytest.mark.asyncio
async def test_empty_plan_warning_logs_without_crashing(caplog: pytest.LogCaptureFixture) -> None:
    orchestrator = _FakeOrchestrator()
    adapter, emitter, plan = await _created(orchestrator)
    orchestrator._plan.steps = []  # type: ignore[union-attr]
    caplog.set_level(logging.WARNING, logger="m365.host.adapters")

    await adapter.run_plan(plan_id=plan.id, session_id=plan.session_id, user_id="user-123", emitter=emitter)

    record = next(r for r in caplog.records if "no executable steps" in r.getMessage())
    assert record.plan_id == "plan-test"
    assert emitter.events[-1][0] == "exec.completed"


@pytest.mark.asyncio
async def test_step_execution_requires_explicit_approval_by_default() -> None:
    orchestrator = _FakeOrchestrator()
    adapter, emitter, plan = await _created(orchestrator)

    with pytest.raises(ApprovalRequiredError):
        await adapter.run_plan(plan_id=plan.id, session_id=plan.session_id, user_id="user-123", emitter=emitter)

    assert orchestrator.cosmos.updated_steps == []  # handle_step_approval was never reached
    assert all(step.status == StepStatus.PLANNED for step in orchestrator._plan.steps)  # type: ignore[union-attr]
    assert ("exec.approval.required", {"planId": "plan-test", "sessionId": "session-test", "stepId": "step-1"}) in (
        emitter.events
    )


@pytest.mark.parametrize(
    "env",
    [
        {"M365_ALLOW_DEV_AUTO_APPROVE": "true"},  # flag without local env
        {"M365_HOST_ENV": "local"},  # local env without the flag
        {"M365_HOST_ENV": "local", "M365_ALLOW_DEV_AUTO_APPROVE": "false"},
        {"M365_HOST_ENV": "prod", "M365_ALLOW_DEV_AUTO_APPROVE": "true"},
        {"OBS_ENVIRONMENT": "local", "M365_ALLOW_DEV_AUTO_APPROVE": "true"},  # shared contract is NOT read
    ],
)
def test_dev_auto_approve_requires_both_settings(monkeypatch: pytest.MonkeyPatch, env: Dict[str, str]) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert dev_auto_approve_enabled() is False


def test_dev_auto_approve_enabled_only_with_both_settings(dev_auto_approve: None) -> None:
    assert host_env_is_local() is True
    assert dev_auto_approve_enabled() is True


@pytest.mark.asyncio
async def test_explicit_approval_from_verified_user_runs_steps_without_dev_bypass() -> None:
    orchestrator = _FakeOrchestrator()
    adapter, emitter, plan = await _created(orchestrator)
    approvals = {sid: StepApproval(step_id=sid, approver_oid="user-123") for sid in ("step-1", "step-2")}

    await adapter.run_plan(
        plan_id=plan.id, session_id=plan.session_id, user_id="user-123", emitter=emitter, approvals=approvals
    )

    assert orchestrator.cosmos.updated_steps == ["step-1", "step-2"]


@pytest.mark.asyncio
async def test_approval_by_a_different_user_is_refused() -> None:
    orchestrator = _FakeOrchestrator()
    adapter, emitter, plan = await _created(orchestrator)
    approvals = {"step-1": StepApproval(step_id="step-1", approver_oid="someone-else")}

    with pytest.raises(ApprovalRequiredError):
        await adapter.run_plan(
            plan_id=plan.id, session_id=plan.session_id, user_id="user-123", emitter=emitter, approvals=approvals
        )
    assert orchestrator.cosmos.updated_steps == []


@pytest.mark.asyncio
async def test_continuation_by_non_owner_is_rejected(dev_auto_approve: None) -> None:
    orchestrator = _FakeOrchestrator()
    adapter, emitter, plan = await _created(orchestrator, user_id="owner-oid")

    with pytest.raises(SessionOwnershipError):
        await adapter.run_plan(plan_id=plan.id, session_id=plan.session_id, user_id="attacker-oid", emitter=emitter)
    assert orchestrator.cosmos.updated_steps == []


# --------------------------------------------------------------------------------------
# P00-T04 hotfix: host app.py (COND-SEC-01). The Microsoft 365 SDK is stubbed so the test is
# independent of the installed SDK version.
# --------------------------------------------------------------------------------------


def _install_microsoft_agents_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install clearly labelled SDK test doubles; the real-SDK contract lives in
    ``test_m365_real_sdk_contract.py`` (P02-T07) and is not satisfied by these stubs."""

    class _AgentApplication:
        def __class_getitem__(cls, item: Any) -> type:
            return cls

        def __init__(self, **kwargs: Any) -> None:
            self.adapter = kwargs.get("adapter")

        def activity(self, *_: Any, **__: Any):
            return lambda fn: fn

    class _Plain:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

    aiohttp_mod = types.ModuleType("microsoft_agents.hosting.aiohttp")
    aiohttp_mod.CloudAdapter = _Plain  # type: ignore[attr-defined]
    aiohttp_mod.jwt_authorization_middleware = lambda *a, **k: None  # type: ignore[attr-defined]
    aiohttp_mod.start_agent_process = lambda *a, **k: None  # type: ignore[attr-defined]
    core_mod = types.ModuleType("microsoft_agents.hosting.core")
    core_mod.AgentApplication = _AgentApplication  # type: ignore[attr-defined]
    core_mod.AgentAuthConfiguration = _Plain  # type: ignore[attr-defined]
    core_mod.MemoryStorage = _Plain  # type: ignore[attr-defined]
    core_mod.TurnContext = _Plain  # type: ignore[attr-defined]
    core_mod.TurnState = _Plain  # type: ignore[attr-defined]
    msal_mod = types.ModuleType("microsoft_agents.authentication.msal")
    msal_mod.MsalConnectionManager = _Plain  # type: ignore[attr-defined]
    # Deliberately empty: ``from microsoft_agents.activity import Activity`` must raise ImportError
    # under the doubles, which is the documented ``sdk_compat.to_activity`` pass-through case.
    activity_mod = types.ModuleType("microsoft_agents.activity")
    hosting_mod = types.ModuleType("microsoft_agents.hosting")
    authentication_mod = types.ModuleType("microsoft_agents.authentication")
    root_mod = types.ModuleType("microsoft_agents")
    for name, mod in (
        ("microsoft_agents", root_mod),
        ("microsoft_agents.activity", activity_mod),
        ("microsoft_agents.authentication", authentication_mod),
        ("microsoft_agents.authentication.msal", msal_mod),
        ("microsoft_agents.hosting", hosting_mod),
        ("microsoft_agents.hosting.aiohttp", aiohttp_mod),
        ("microsoft_agents.hosting.core", core_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "m365.host.app", raising=False)


@pytest.fixture
def host_app(monkeypatch: pytest.MonkeyPatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "filters", list(root.filters))
    for handler in root.handlers:
        monkeypatch.setattr(handler, "filters", list(handler.filters))
    host_logger = logging.getLogger("m365.host")
    monkeypatch.setattr(host_logger, "filters", list(host_logger.filters))
    _install_microsoft_agents_stubs(monkeypatch)
    module = importlib.import_module("m365.host.app")
    monkeypatch.setattr(module, "FEATURE_ENABLED", True)
    monkeypatch.setattr(module, "_adapter_instance", None)
    yield module
    sys.modules.pop("m365.host.app", None)


class _Context:
    def __init__(self, *, value: Optional[dict] = None, text: str = "", oid: Optional[str] = None,
                 channel_id: str = "29:teams-id") -> None:
        sender = SimpleNamespace(id=channel_id, aad_object_id=oid)
        self.activity = SimpleNamespace(value=value or {}, text=text, from_property=sender)
        self.sent: List[Any] = []

    async def send_activity(self, activity: Any) -> None:
        self.sent.append(activity)


class _ExplodingAdapter:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def create_plan(self, **_: Any):
        raise self._exc

    async def run_plan(self, **_: Any):
        raise self._exc


def _flatten(sent: List[Any]) -> str:
    return repr(sent)


def _start_host_for_logging(host_app, monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """Run the standalone startup with an unfiltered, normally formatted output handler."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "filters", [])
    for handler in root.handlers:
        monkeypatch.setattr(handler, "filters", [])
    output = io.StringIO()
    stream_handler = logging.StreamHandler(output)
    monkeypatch.setattr(root, "handlers", [*root.handlers, stream_handler])
    monkeypatch.setattr(host_app.LOGGER, "filters", [])
    monkeypatch.setenv("M365_HOST_ENV", "local")
    monkeypatch.setattr(host_app, "run_app", lambda *args, **kwargs: None)
    host_app.main()
    return output


@pytest.mark.asyncio
async def test_create_plan_failure_is_sanitized_correlated_and_does_not_log_query(
    host_app, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from accelerator_common.observability import RedactingLogFilter

    secret_query = "ACME merger due diligence for John Doe SSN 123-45-6789"
    host_app._adapter_instance = _ExplodingAdapter(RuntimeError("cosmos key=SECRET-INTERNAL-DETAIL"))
    caplog.set_level(logging.INFO, logger="m365.host")
    output = _start_host_for_logging(host_app, monkeypatch)
    assert any(isinstance(f, RedactingLogFilter) for f in host_app.LOGGER.filters)
    ctx = _Context(value={"objective": secret_query}, oid="oid-1")

    await host_app._run_research(ctx, None)

    wire = _flatten(ctx.sent)
    assert "SECRET-INTERNAL-DETAIL" not in wire  # raw exception text never reaches the client
    failed = next(a for a in ctx.sent if isinstance(a, dict) and a.get("name") == "exec.failed")
    correlation_id = failed["value"]["correlationId"]
    assert len(correlation_id) == 32 and correlation_id in wire

    record = next(r for r in caplog.records if r.getMessage().startswith("Failed to create plan"))
    assert record.objective_len == len(secret_query)
    assert record.correlation_id == correlation_id
    assert correlation_id in record.getMessage() and correlation_id in output.getvalue()
    assert "John Doe" not in caplog.text and "123-45-6789" not in caplog.text  # client query text not logged
    assert record.exc_info is None
    assert record.exc_text and "Traceback (most recent call last):" in record.exc_text
    assert "RuntimeError" in record.exc_text
    assert "SECRET-INTERNAL-DETAIL" not in caplog.text
    assert "SECRET-INTERNAL-DETAIL" not in output.getvalue()
    assert "RuntimeError" in output.getvalue()


@pytest.mark.asyncio
async def test_continue_failure_logs_with_extra_and_is_sanitized(
    host_app, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    host_app._adapter_instance = _ExplodingAdapter(RuntimeError("INTERNAL-TRACE"))
    caplog.set_level(logging.INFO, logger="m365.host")
    output = _start_host_for_logging(host_app, monkeypatch)
    ctx = _Context(value={"decision": "continue", "planId": "p1", "sessionId": "s1"}, oid="oid-1")

    await host_app._run_research(ctx, None)

    record = next(r for r in caplog.records if r.getMessage().startswith("Failed to execute plan"))
    assert (record.plan_id, record.session_id) == ("p1", "s1")
    assert "INTERNAL-TRACE" not in _flatten(ctx.sent)
    failure = next(a for a in ctx.sent if isinstance(a, dict) and a.get("name") == "exec.failed")
    assert failure["value"]["correlationId"] == record.correlation_id
    assert record.correlation_id in output.getvalue()
    assert "INTERNAL-TRACE" not in output.getvalue() and "RuntimeError" in output.getvalue()


@pytest.mark.asyncio
async def test_approval_required_and_ownership_errors_get_safe_messages(host_app) -> None:
    ctx = _Context(value={"decision": "continue", "planId": "p1", "sessionId": "s1"}, oid="oid-1")
    host_app._adapter_instance = _ExplodingAdapter(ApprovalRequiredError(step_id="step-1", plan_id="p1"))
    await host_app._run_research(ctx, None)
    assert any("explicit approval" in str(a) for a in ctx.sent)

    ctx2 = _Context(value={"decision": "continue", "planId": "p1", "sessionId": "s1"}, oid="oid-1")
    host_app._adapter_instance = _ExplodingAdapter(SessionOwnershipError("owner is attacker@example.com"))
    await host_app._run_research(ctx2, None)
    assert "attacker@example.com" not in _flatten(ctx2.sent)
    assert any("not found for your account" in str(a) for a in ctx2.sent)


@pytest.mark.asyncio
async def test_turn_without_verified_aad_object_id_is_rejected_outside_local(host_app) -> None:
    host_app._adapter_instance = _ExplodingAdapter(AssertionError("adapter must not be reached"))
    ctx = _Context(value={"decision": "continue", "planId": "p1", "sessionId": "s1"}, oid=None)

    await host_app._run_research(ctx, None)

    assert any("identity could not be verified" in str(a) for a in ctx.sent)


def test_user_identity_uses_aad_object_id_and_dev_fallback_only_when_local(
    host_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert host_app._extract_verified_user(_Context(oid="oid-9")) == "oid-9"
    assert host_app._extract_verified_user(_Context(oid=None)) is None
    monkeypatch.setenv("M365_HOST_ENV", "local")
    assert host_app._extract_verified_user(_Context(oid=None, channel_id="29:dev")) == "29:dev"


def test_startup_fails_fast_without_auth_outside_local(host_app, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="authentication is not configured"):
        host_app.require_auth_configuration(None)
    host_app.require_auth_configuration(object())  # configured: fine

    monkeypatch.setenv("M365_HOST_ENV", "local")
    host_app.require_auth_configuration(None)  # dev only


def test_main_refuses_to_start_unauthenticated_outside_local(host_app, monkeypatch: pytest.MonkeyPatch) -> None:
    started: List[Any] = []
    monkeypatch.setattr(host_app, "_build_auth_configuration", lambda _settings: None)
    monkeypatch.setattr(host_app, "run_app", lambda *a, **k: started.append(True))

    with pytest.raises(RuntimeError):
        host_app.main()
    assert started == []
