"""Chat autorun API router."""

from __future__ import annotations

import logging
import hmac
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from accelerator_common.hitl.audit_store import ApprovalReplayError
from accelerator_common.hitl.run_lock import WorkflowBusyError
from accelerator_common.persistence.checkpoint_store import CheckpointConflict

from ..auth.ownership import get_authenticated_user_details
from ..auth.ownership import assert_plan_owner, require_approval_context, require_user_id
from ..infra.settings import Settings
from ..models.chat_models import (
    ChatCancelRequest,
    ChatConfigResponse,
    ChatConfirmRequest,
    ChatConfirmResponse,
    ChatObjectiveRequest,
    ChatObjectiveResponse,
    ChatStatusResponse,
)
from ..models.task_models import InputTask, PlanApprovalFeedback, PlanStatus, StepStatus
from ..services.chat_pubsub import ChatPubSubPublisher
from ..services.chat_runner import ChatRunManager, RunAlreadyActiveError
from ..services.task_orchestrator import ApprovalMismatchError, StepAlreadyDecidedError, TaskOrchestrator
from .orchestration import get_task_orchestrator

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["chat"], include_in_schema=False)

_chat_publisher: Optional[ChatPubSubPublisher] = None
_chat_run_manager = ChatRunManager()

@router.get("/config", response_model=ChatConfigResponse)
async def get_chat_config() -> ChatConfigResponse:
    """Expose server-side chat feature configuration."""

    settings = Settings()
    return ChatConfigResponse(enabled=settings.enable_chat_autorun)


def _ensure_feature_enabled(settings: Settings) -> None:
    if not settings.enable_chat_autorun:
        raise HTTPException(status_code=404, detail="Chat autorun is disabled")


def _get_chat_publisher(settings: Settings) -> ChatPubSubPublisher:
    global _chat_publisher
    if _chat_publisher is None:
        _chat_publisher = ChatPubSubPublisher(settings)
    return _chat_publisher


@router.post("/objective", response_model=ChatObjectiveResponse)
async def create_chat_plan(
    payload: ChatObjectiveRequest,
    request: Request,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
):
    """Create a new plan for the chat autorun experience."""
    settings = Settings()
    _ensure_feature_enabled(settings)

    user_details = get_authenticated_user_details(request_headers=request.headers)
    user_id = user_details.get("user_principal_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="User authentication required")

    logger.info("Chat objective received")

    input_task = InputTask(
        description=payload.objective,
        user_id=user_id,
        ticker=payload.ticker,
        scope=payload.scope,
    )

    plan_with_steps = await orchestrator.create_plan_from_objective(input_task)

    publisher = _get_chat_publisher(settings)
    access = await publisher.get_client_access(user_id=user_id, task_id=plan_with_steps.id)

    response = ChatObjectiveResponse(
        task_id=plan_with_steps.id,
        session_id=plan_with_steps.session_id,
        plan=plan_with_steps,
        web_pubsub_url=access.get("url") if access else None,
        web_pubsub_group=access.get("group") if access else None,
    )

    logger.info(
        "Chat plan created task_id=%s session_id=%s steps=%d",
        plan_with_steps.id,
        plan_with_steps.session_id,
        len(plan_with_steps.steps),
    )

    return response


@router.post("/confirm", response_model=ChatConfirmResponse)
async def confirm_chat_plan(
    payload: ChatConfirmRequest,
    request: Request,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
):
    """Confirm or modify a generated plan prior to autonomous execution.

    The caller must own the plan. ``continue`` requires explicit step approval
    (``approved_step_ids`` or ``approve_all_steps``); it never auto-approves.
    """
    settings = Settings()
    _ensure_feature_enabled(settings)

    plan = await assert_plan_owner(orchestrator.cosmos, payload.task_id, payload.session_id, user_id)

    session_id = plan.session_id

    if _chat_run_manager.is_running(payload.task_id):
        raise HTTPException(status_code=409, detail="A run is already active for this plan")
    if payload.action == "continue" and payload.steps:
        raise HTTPException(status_code=400, detail="Save changes and review the persisted plan before continuing")
    if payload.action == "continue" and not payload.approve_all_steps and not payload.approved_step_ids:
        raise HTTPException(
            status_code=400,
            detail="Explicit step approval required: supply approved_step_ids or approve_all_steps=true",
        )

    if payload.steps:
        try:
            async with orchestrator.lock_plan(payload.task_id) as lease:
                existing = await orchestrator.cosmos.get_steps_by_plan(payload.task_id, session_id)
                if len(existing) != plan.total_steps:
                    raise HTTPException(status_code=409, detail="Persisted plan is incomplete")
                if any(step.status == StepStatus.EXECUTING for step in existing):
                    raise HTTPException(status_code=409, detail="A step requires recovery review")
                pending = []
                for patch in payload.steps:
                    step = await orchestrator.cosmos.get_step(patch.id, session_id)
                    if not step or step.plan_id != payload.task_id:
                        raise HTTPException(status_code=404, detail="Step not found")
                    if str(getattr(step, "user_id", "")) != str(user_id):
                        raise HTTPException(status_code=403, detail="Caller does not own this step")
                    if step.status not in {StepStatus.PLANNED, StepStatus.AWAITING_FEEDBACK, StepStatus.ACTION_REQUESTED}:
                        raise HTTPException(status_code=409, detail="A decided or executing step cannot be edited")
                    pending.append((patch, step))
                await lease.begin("plan_edit", session_id=session_id, target_id=payload.task_id)
                for patch, step in pending:
                    if patch.action is not None:
                        step.action = patch.action
                    if patch.human_feedback is not None:
                        step.human_feedback = patch.human_feedback
                    await orchestrator.cosmos.update_step(step)
                refreshed_plan = await orchestrator.cosmos.get_plan(payload.task_id, session_id)
                refreshed_steps = await orchestrator.cosmos.get_steps_by_plan(payload.task_id, session_id)
                if not refreshed_plan or len(refreshed_steps) != refreshed_plan.total_steps:
                    raise HTTPException(status_code=409, detail="Persisted plan is incomplete")
                await orchestrator.prepare_approval_gates(refreshed_plan, refreshed_steps)
                await lease.advance("persisted")
                lease.unsafe = False
        except WorkflowBusyError as exc:
            raise HTTPException(status_code=409, detail="The plan is already changing") from exc

    plan_with_steps = await orchestrator.get_plan_with_steps(payload.task_id, session_id)
    if not plan_with_steps:
        raise HTTPException(status_code=404, detail="Unable to load plan state")

    if payload.action == "modify":
        return ChatConfirmResponse(task_id=plan_with_steps.id, session_id=session_id, plan=plan_with_steps)

    auth = await require_approval_context(request)
    actor = auth.actor
    if (
        not payload.plan_approval_hash
        or len(payload.plan_approval_hash) != 64
        or not all(char in "0123456789abcdef" for char in payload.plan_approval_hash)
        or not hmac.compare_digest(payload.plan_approval_hash, plan_with_steps.plan_approval_hash)
    ):
        raise HTTPException(status_code=409, detail="Plan changed; refresh and review it again")

    plan_step_ids = {s.id for s in plan_with_steps.steps}
    if payload.approve_all_steps:
        approved_ids = set(plan_step_ids)
    else:
        approved_ids = set(payload.approved_step_ids or [])
        unknown = approved_ids - plan_step_ids
        if unknown:
            raise HTTPException(status_code=404, detail="Approved step id not part of this plan")

    if set(payload.approval_hashes) != approved_ids:
        raise HTTPException(status_code=400, detail="Each approved step requires its reviewed hash")
    for step in plan_with_steps.steps:
        if step.id not in approved_ids:
            continue
        supplied = payload.approval_hashes[step.id]
        if len(supplied) != 64 or not all(char in "0123456789abcdef" for char in supplied) or not hmac.compare_digest(
            supplied, step.approval_hash
        ):
            raise HTTPException(status_code=409, detail="Plan changed; refresh and review it again")

    if not plan_with_steps.plan_approved:
        try:
            plan_with_steps = await orchestrator.handle_plan_approval(
                PlanApprovalFeedback(
                    plan_id=payload.task_id,
                    session_id=session_id,
                    approved=True,
                    approval_hash=payload.plan_approval_hash,
                ),
                actor=actor,
            )
        except (ApprovalMismatchError, StepAlreadyDecidedError, ApprovalReplayError, CheckpointConflict, WorkflowBusyError) as exc:
            raise HTTPException(status_code=409, detail="Plan changed or is already being decided") from exc

    publisher = _get_chat_publisher(settings)
    logger.info(
        "confirm_chat_plan: starting run task_id=%s session_id=%s approved_steps=%d",
        plan_with_steps.id,
        session_id,
        len(approved_ids),
    )
    try:
        await _chat_run_manager.start_run(
            task_id=plan_with_steps.id,
            session_id=session_id,
            user_id=user_id,
            orchestrator=orchestrator,
            publisher=publisher,
            approved_step_ids=approved_ids,
            approved_step_hashes=dict(payload.approval_hashes),
            actor=actor,
            assertion=auth.assertion,
        )
    except RunAlreadyActiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return ChatConfirmResponse(task_id=plan_with_steps.id, session_id=session_id, plan=plan_with_steps)


@router.post("/cancel")
async def cancel_chat_run(
    payload: ChatCancelRequest,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
):
    settings = Settings()
    _ensure_feature_enabled(settings)

    plan = await assert_plan_owner(orchestrator.cosmos, payload.task_id, payload.session_id, user_id)

    cancelled = await _chat_run_manager.cancel_run(task_id=payload.task_id)
    if cancelled:
        return {"message": "Cancellation requested"}

    try:
        async with orchestrator.lock_plan(payload.task_id) as lease:
            plan = await assert_plan_owner(orchestrator.cosmos, payload.task_id, session_id=plan.session_id, user_id=user_id)
            steps = await orchestrator.cosmos.get_steps_by_plan(payload.task_id, plan.session_id)
            if len(steps) != plan.total_steps or any(step.status == StepStatus.EXECUTING for step in steps):
                raise HTTPException(status_code=409, detail="Plan requires recovery review before cancellation")
            await lease.begin("chat_cancel", session_id=plan.session_id, target_id=plan.id)
            plan.overall_status = PlanStatus.CANCELLED
            await orchestrator.cosmos.update_plan(plan)
            await lease.advance("persisted")
            lease.unsafe = False
    except WorkflowBusyError as exc:
        raise HTTPException(status_code=409, detail="The plan is already changing") from exc
    return {"message": "No active run to cancel, plan marked cancelled"}


@router.get("/status", response_model=ChatStatusResponse)
async def get_chat_status(
    taskId: str,
    sessionId: Optional[str] = None,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
):
    settings = Settings()
    _ensure_feature_enabled(settings)

    plan = await assert_plan_owner(orchestrator.cosmos, taskId, sessionId, user_id)
    session_id = plan.session_id
    plan_with_steps = await orchestrator.get_plan_with_steps(taskId, session_id)
    if not plan_with_steps:
        raise HTTPException(status_code=404, detail=f"Plan {taskId} not found")

    messages = await orchestrator.cosmos.get_messages_by_plan(taskId)

    return ChatStatusResponse(
        task_id=plan_with_steps.id,
        session_id=plan_with_steps.session_id,
        plan=plan_with_steps,
        messages=messages,
    )
