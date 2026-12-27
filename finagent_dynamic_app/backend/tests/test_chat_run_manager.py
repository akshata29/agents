"""Chat-run behavior with unit doubles; no live-service acceptance is implied."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from app.models.task_models import ActionResponse, AgentType, Plan, PlanStatus, PlanWithSteps, Step, StepStatus
from app.services.chat_runner import ChatRunManager, RunAlreadyActiveError
from durable_test_utils import LeaseDouble


class _Store:
    def __init__(self):
        self.plan = Plan(id="plan", session_id="session", user_id="owner", initial_goal="research", total_steps=1)
        self.step = Step(
            id="step", plan_id="plan", session_id="session", user_id="owner",
            action="Analyze", agent=AgentType.COMPANY,
        )

    async def get_messages_by_plan(self, _plan_id):
        return []

    async def get_plan(self, _plan_id, _session_id):
        return self.plan

    async def update_plan(self, _plan):
        return None


class _Orchestrator:
    def __init__(self, *, succeeds: bool):
        self.cosmos = _Store()
        self.succeeds = succeeds
        self.feedback = []

    async def get_plan_with_steps(self, _plan_id, _session_id):
        return PlanWithSteps(**self.cosmos.plan.model_dump(), steps=[self.cosmos.step])

    async def handle_step_approval(self, feedback, *, actor=None, assertion=None):
        self.feedback.append(feedback)
        assert feedback.approval_hash == self.cosmos.step.approval_hash
        self.cosmos.step.status = StepStatus.COMPLETED if self.succeeds else StepStatus.FAILED
        if self.succeeds:
            self.cosmos.plan.overall_status = PlanStatus.COMPLETED
        return ActionResponse(
            step_id="step", plan_id="plan", session_id="session", success=self.succeeds
        )

    @asynccontextmanager
    async def lock_plan(self, _plan_id):
        yield LeaseDouble()


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_chat_run_preserves_reviewed_hash_and_reports_actual_outcome(succeeds):
    orchestrator = _Orchestrator(succeeds=succeeds)
    publisher = type("Publisher", (), {"send_event": AsyncMock()})()
    manager = ChatRunManager()
    await manager.start_run(
        task_id="plan",
        session_id="session",
        user_id="owner",
        orchestrator=orchestrator,
        publisher=publisher,
        approved_step_ids={"step"},
        approved_step_hashes={"step": orchestrator.cosmos.step.approval_hash},
    )
    worker = manager._tasks["plan"]
    await worker

    assert len(orchestrator.feedback) == 1
    assert orchestrator.cosmos.plan.overall_status == (
        PlanStatus.COMPLETED if succeeds else PlanStatus.FAILED
    )
    assert publisher.send_event.await_count > 0


@pytest.mark.asyncio
async def test_shutdown_cancels_owned_chat_workers():
    manager = ChatRunManager()
    worker = asyncio.create_task(asyncio.sleep(60))
    manager._tasks["plan"] = worker
    await manager.shutdown()
    assert worker.done()
    assert manager._tasks == {}


@pytest.mark.asyncio
async def test_duplicate_run_is_reported_as_conflict(monkeypatch):
    manager = ChatRunManager()

    async def block(**_kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(manager, "_run_plan", block)
    args = {
        "task_id": "plan", "session_id": "session", "user_id": "owner",
        "orchestrator": _Orchestrator(succeeds=True),
        "publisher": type("Publisher", (), {"send_event": AsyncMock()})(),
        "approved_step_ids": {"step"}, "approved_step_hashes": {"step": "hash"},
    }
    await manager.start_run(**args)
    with pytest.raises(RunAlreadyActiveError):
        await manager.start_run(**args)
    await manager.shutdown()


def test_old_worker_completion_does_not_remove_a_new_worker():
    manager = ChatRunManager()
    old_worker, new_worker = object(), object()
    manager._tasks["plan"] = new_worker
    manager._cleanup("plan", old_worker)
    assert manager._tasks["plan"] is new_worker
