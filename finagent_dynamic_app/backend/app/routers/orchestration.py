"""
Orchestration API Router

REST API endpoints for task planning, approval workflow, and execution.
Uses TaskOrchestrator service to bridge framework patterns with Cosmos storage.
"""

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Depends, Query, Request
import structlog
from accelerator_common.hitl.approvals import ApprovalActor
from accelerator_common.hitl.audit_store import ApprovalReplayError
from accelerator_common.hitl.run_lock import WorkflowBusyError
from accelerator_common.hitl.run_lock import WorkflowLease
from accelerator_common.persistence.checkpoint_store import CheckpointConflict

from ..models.task_models import (
    InputTask, Plan, Step, HumanFeedback, PlanApprovalFeedback, AgentMessage,
    PlanWithSteps, TaskListItem, ActionResponse, StepStatus
)
from ..services.task_orchestrator import ApprovalMismatchError, StepAlreadyDecidedError, TaskOrchestrator
from ..services.task_injector import TaskInjector
from ..persistence.finagent_state_repository import FinAgentStateRepository, LegacySessionReadOnlyError
from ..auth.ownership import get_authenticated_user_details
from ..auth.ownership import (
    ApprovalContext,
    assert_plan_owner,
    assert_session_owner,
    assert_step_owner,
    require_approval_actor,
    require_approval_context,
    require_user_id,
)
from ..infra.settings import Settings

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api", tags=["orchestration"])


@router.get("/auth/me")
async def authenticated_user(request: Request) -> dict[str, Optional[str]]:
    """Return non-secret identity information for the validated web caller."""
    user = get_authenticated_user_details(request.headers)
    return {
        "display_name": user["user_name"],
        "identity_assurance": user["identity_assurance"],
    }


# Dependency to get TaskOrchestrator instance
_task_orchestrator: Optional[TaskOrchestrator] = None


async def get_task_orchestrator() -> TaskOrchestrator:
    """Return the lifespan-owned orchestrator without opening a second set of clients."""
    if _task_orchestrator is None:
        raise HTTPException(status_code=503, detail="Application is not ready")
    return _task_orchestrator


async def _owned_plan(
    session_id: str,
    plan_id: str,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
) -> str:
    """Route dependency: 401 if unauthenticated, 403/404 unless caller owns the plan."""
    await assert_plan_owner(orchestrator.cosmos, plan_id, session_id, user_id)
    return user_id


async def _owned_session(
    session_id: str,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
) -> str:
    """Route dependency: 401 if unauthenticated, 403/404 unless caller owns the session."""
    await assert_session_owner(orchestrator.cosmos, session_id, user_id)
    return user_id


async def _owned_session_messages(
    session_id: str,
    plan_id: Optional[str] = Query(None),
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
) -> str:
    """Route dependency for message reads (optionally filtered by plan)."""
    if plan_id:
        await assert_plan_owner(orchestrator.cosmos, plan_id, session_id, user_id)
    else:
        await assert_session_owner(orchestrator.cosmos, session_id, user_id)
    return user_id


async def _owned_session_for_listing(
    session_id: str,
    user_id: Optional[str] = Query(None),
    caller_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
) -> str:
    """Route dependency: ignores a caller-supplied user_id unless it matches the principal."""
    if user_id and user_id != caller_id:
        raise HTTPException(status_code=403, detail="user_id does not match authenticated caller")
    await assert_session_owner(orchestrator.cosmos, session_id, caller_id)
    return caller_id


@router.post(
    "/input_task",
    response_model=PlanWithSteps,
    dependencies=[Depends(require_user_id)],
)
async def create_plan_from_objective(
    input_task: InputTask,
    request: Request,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Create an execution plan from user objective.
    
    Uses framework's DynamicPlanner to generate a structured plan with steps.
    Each step must be approved before execution.
    Automatically extracts user_id from authentication headers.
    
    **Request Body:**
    ```json
    {
      "objective": "Analyze MSFT stock comprehensively",
      "user_id": "user123",
      "session_id": "session-abc-123",
      "metadata": {
        "ticker": "MSFT"
      }
    }
    ```
    
    **Response:**
    Returns a Plan with pending steps awaiting approval.
    """
    # Extract user_id from authentication headers
    authenticated_user = get_authenticated_user_details(request_headers=request.headers)
    user_id = authenticated_user["user_principal_id"]
    
    if not user_id:
        logger.error("API: No user_principal_id found in headers")
        raise HTTPException(status_code=400, detail="User authentication required")
    
    # A caller-supplied session_id must not attach to another user's session/plan.
    if input_task.session_id:
        await assert_session_owner(
            orchestrator.cosmos, input_task.session_id, user_id, allow_missing=True
        )

    # Override user_id in input_task with authenticated user
    input_task.user_id = user_id
    
    logger.info(
        "API: Creating plan from objective",
        objective_length=len(input_task.description),
        session_id=input_task.session_id,
        ticker=input_task.ticker,
    )

    try:
        plan = await orchestrator.create_plan_from_objective(input_task)
        
        logger.info(
            "API: Plan created successfully",
            plan_id=plan.id,
            steps_count=len(plan.steps),
        )
        
        return plan

    except Exception as e:
        logger.error(
            "API: Failed to create plan",
            error_type=type(e).__name__,
            objective_length=len(input_task.description),
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to create plan. Check service access and backend logs."
        )


@router.get(
    "/plans/{session_id}/{plan_id}",
    response_model=PlanWithSteps,
    dependencies=[Depends(_owned_plan)],
)
async def get_plan_details(
    session_id: str,
    plan_id: str,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Retrieve plan with all steps.
    
    **Path Parameters:**
    - `session_id`: Session identifier (partition key)
    - `plan_id`: Plan identifier
    
    **Response:**
    Returns full plan details including all steps and their current status.
    """
    logger.info(
        "API: Retrieving plan",
        plan_id=plan_id,
        session_id=session_id
    )

    try:
        plan = await orchestrator.get_plan_with_steps(plan_id, session_id)
        
        if not plan:
            raise HTTPException(
                status_code=404,
                detail=f"Plan {plan_id} not found in session {session_id}"
            )
        
        logger.info(
            "API: Plan retrieved",
            plan_id=plan_id,
            steps_count=len(plan.steps) if plan.steps else 0
        )
        
        return plan

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "API: Failed to retrieve plan",
            error_type=type(e).__name__,
            plan_id=plan_id
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve plan. Check service access and backend logs."
        )


@router.get("/plans/{session_id}/{plan_id}/recovery")
async def inspect_plan_recovery(
    session_id: str,
    plan_id: str,
    user_id: str = Depends(require_user_id),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
) -> Dict[str, Any]:
    """Report potentially interrupted work without unlocking or retrying it."""
    plan = await assert_plan_owner(orchestrator.cosmos, plan_id, session_id, user_id)
    try:
        lock = await WorkflowLease.inspect(orchestrator._approval_service().store, plan_id)
        if lock.get("session_id") not in (None, session_id):
            raise RuntimeError("Workflow lock session does not match")
        steps = await orchestrator.cosmos.get_steps_by_plan(plan_id, session_id)
        incomplete = len(steps) != plan.total_steps
        executing = [step for step in steps if step.status == StepStatus.EXECUTING]
        state = (
            "active_or_interrupted" if lock["locked"]
            else "incomplete_step_set" if incomplete
            else "unreconciled_execution" if executing
            else "no_recovery_issue"
        )
        gate = None
        operation = lock.get("operation")
        target = lock.get("target_id")
        digest = lock.get("payload_sha256")
        if operation in {"plan_approval", "step_approval"} and target and digest:
            if operation == "plan_approval" and target != plan_id:
                raise RuntimeError("Plan approval lock target does not match")
            if operation == "step_approval" and not any(step.id == target for step in steps):
                raise RuntimeError("Step approval lock target does not match")
            gate = await orchestrator._approval_service().inspect_gate(
                run_id=plan_id,
                session_id=session_id,
                kind=operation,
                target=target,
                payload_sha256=digest,
            )
        return {
            "plan_id": plan_id,
            "session_id": session_id,
            "state": state,
            "operation": operation,
            "phase": lock.get("phase"),
            "target_id": target,
            "started_at_utc": lock.get("started_at_utc"),
            "updated_at_utc": lock.get("updated_at_utc"),
            "incomplete_step_set": incomplete,
            "executing_step_ids": [step.id for step in executing],
            "approval": gate,
            "automatic_retry_allowed": False,
            "guidance": (
                "The operation may still be active or its outcome may be uncertain. "
                "Do not retry or unlock it automatically. Stop all relevant workers, inspect "
                "the persisted step, checkpoint and audit, and obtain an explicit recovery decision."
                if state != "no_recovery_issue" else "No interrupted operation is currently recorded."
            ),
        }
    except Exception as exc:
        logger.error("API: Recovery inspection failed", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Recovery state is unavailable. Check storage access.") from exc


@router.get("/tasks", response_model=List[TaskListItem])
async def list_all_tasks(
    request: Request,
    limit: int = Query(50, description="Maximum number of tasks to return"),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    List all research tasks for the authenticated user across all sessions.
    
    **Query Parameters:**
    - `limit`: Maximum number of tasks to return (default: 50)
    
    **Response:**
    Returns list of task summaries for the authenticated user, ordered by creation time (most recent first).
    """
    # Extract authenticated user details
    authenticated_user = get_authenticated_user_details(request_headers=request.headers)
    user_id = authenticated_user.get("user_principal_id")
    
    if not user_id:
        logger.error("API: No user_principal_id found in headers")
        raise HTTPException(status_code=401, detail="User authentication required")
    
    logger.info("API: Listing all tasks", limit=limit)

    try:
        # Get all sessions from Cosmos filtered by authenticated user
        sessions = await orchestrator.cosmos.get_all_sessions(limit=limit, user_id=user_id)
        
        # For each session, get the plan and build TaskListItem
        task_list = []
        for session in sessions:
            # Get plan for this session
            plan = await orchestrator.cosmos.get_plan_by_session(session.session_id)
            
            if plan:
                # Get steps to calculate progress
                steps = await orchestrator.cosmos.get_steps_by_plan(plan.id, session.session_id)
                
                completed_steps = sum(1 for s in steps if s.status == StepStatus.COMPLETED)
                
                task_item = TaskListItem(
                    id=plan.id,
                    session_id=session.session_id,
                    initial_goal=plan.initial_goal[:200],  # Truncate if too long
                    overall_status=plan.overall_status,
                    total_steps=plan.total_steps,
                    completed_steps=completed_steps,
                    timestamp=plan.timestamp,
                    ticker=plan.ticker
                )
                task_list.append(task_item)
        
        logger.info("API: All tasks listed", count=len(task_list))
        
        return task_list

    except Exception as e:
        logger.error("API: Failed to list all tasks", error_type=type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail="Failed to list tasks. Check service access and backend logs."
        )


@router.get("/history", response_model=List[Dict[str, Any]])
async def get_user_history(
    request: Request,
    limit: int = Query(20, description="Maximum number of history items to return"),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Retrieve user's task history with objectives and status.
    
    Automatically extracts user_id from authentication headers for multi-user isolation.
    
    **Query Parameters:**
    - `limit`: Maximum number of history items to return (default: 20)
    
    **Response:**
    Returns list of user's tasks/plans with:
    - session_id: Session identifier
    - plan_id: Plan identifier
    - objective: The task objective/goal
    - status: Overall plan status
    - created_at: When the plan was created
    - steps_count: Number of steps in the plan
    
    Ordered by most recent first.
    """
    # Extract user_id from authentication headers
    authenticated_user = get_authenticated_user_details(request_headers=request.headers)
    user_id = authenticated_user["user_principal_id"]
    
    if not user_id:
        logger.error("API: No user_principal_id found in headers")
        raise HTTPException(status_code=400, detail="User authentication required")
    
    logger.info("API: Retrieving user history", limit=limit)

    try:
        # Per-request repository bound to the verified caller's user_id (multi-user isolation).
        repository = FinAgentStateRepository(
            endpoint=orchestrator.cosmos.endpoint,
            database_name=orchestrator.cosmos.database_name,
            container_name=orchestrator.cosmos.container_name,
            user_id=user_id,  # Set user_id for filtering
            tenant_id=orchestrator.cosmos.tenant_id,
            client_id=orchestrator.cosmos.client_id,
            state_container_name=orchestrator.cosmos.state_container_name,
        )

        # ``async with`` guarantees the Cosmos client and credential are closed even when the read fails.
        async with repository:
            history = await repository.get_user_history(limit=limit)

        logger.info("API: User history retrieved", count=len(history))

        return history

    except Exception as e:
        logger.error("API: Failed to retrieve user history", error_type=type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve user history. Check service access and backend logs."
        )


@router.delete("/sessions/{session_id}", dependencies=[Depends(_owned_session)])
async def delete_session(
    session_id: str,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Delete a session and all related data from CosmosDB.
    
    **Path Parameters:**
    - `session_id`: Session identifier to delete
    
    **Response:**
    Returns success message when session and all related items are deleted.
    """
    logger.info("API: Deleting session", session_id=session_id)

    try:
        plan = await orchestrator.cosmos.get_plan_by_session(session_id)
        if plan:
            async with orchestrator.lock_plan(plan.id) as lease:
                await lease.begin("session_delete", session_id=session_id, target_id=plan.id)
                try:
                    await orchestrator.cosmos.delete_session(session_id)
                except LegacySessionReadOnlyError:
                    lease.unsafe = False
                    raise
                await lease.advance("persisted")
                lease.unsafe = False
        else:
            await orchestrator.cosmos.delete_session(session_id)
        
        logger.info("API: Session deleted successfully", session_id=session_id)
        
        return {"message": f"Session {session_id} deleted successfully"}

    except LegacySessionReadOnlyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorkflowBusyError as exc:
        raise HTTPException(status_code=409, detail="The plan is already changing") from exc
    except Exception as e:
        logger.error("API: Failed to delete session", session_id=session_id, error_type=type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail="Failed to delete session. Check service access and backend logs."
        )


@router.get(
    "/plans/{session_id}",
    response_model=List[TaskListItem],
    dependencies=[Depends(_owned_session_for_listing)],
)
async def list_plans_for_session(
    session_id: str,
    user_id: Optional[str] = Query(
        None, description="Deprecated; ignored. Identity comes from authentication."
    ),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    List all plans for a user session.
    
    **Path Parameters:**
    - `session_id`: Session identifier
    
    **Query Parameters:**
    - `user_id`: User identifier
    
    **Response:**
    Returns list of plan summaries for the session.
    """
    logger.info(
        "API: Listing plans for session",
        session_id=session_id,
    )

    try:
        # FinAgentStateRepository.get_plan_by_session returns a single Plan (or None)
        plan = await orchestrator.cosmos.get_plan_by_session(session_id)

        task_list: List[TaskListItem] = []
        if plan is not None:
            # Get steps to calculate progress (already Step instances)
            steps = await orchestrator.cosmos.get_steps_by_plan(plan.id, session_id)
            completed_steps = sum(1 for s in steps if s.status == StepStatus.COMPLETED)

            task_list.append(
                TaskListItem(
                    id=plan.id,
                    session_id=plan.session_id,
                    initial_goal=plan.initial_goal[:200],
                    overall_status=plan.overall_status,
                    total_steps=plan.total_steps,
                    completed_steps=completed_steps,
                    timestamp=plan.timestamp,
                    ticker=plan.ticker,
                )
            )
        
        logger.info(
            "API: Plans listed",
            session_id=session_id,
            count=len(task_list)
        )
        
        return task_list

    except Exception as e:
        logger.error(
            "API: Failed to list plans",
            error_type=type(e).__name__,
            session_id=session_id
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to list plans. Check service access and backend logs."
        )


@router.post("/approve_plan", response_model=PlanWithSteps)
async def approve_or_reject_plan(
    feedback: PlanApprovalFeedback,
    actor: ApprovalActor = Depends(require_approval_actor),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator),
):
    await assert_plan_owner(orchestrator.cosmos, feedback.plan_id, feedback.session_id, actor.oid)
    try:
        return await orchestrator.handle_plan_approval(feedback, actor=actor)
    except (StepAlreadyDecidedError, ApprovalMismatchError, ApprovalReplayError, CheckpointConflict, WorkflowBusyError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("API: Plan approval failed", error_type=type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to record plan approval. Check service access.") from exc


@router.post("/approve_step", response_model=ActionResponse)
async def approve_or_reject_step(
    feedback: HumanFeedback,
    auth: ApprovalContext = Depends(require_approval_context),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Approve or reject a step for execution.
    
    When approved, the step is executed using framework's HandoffPattern or GroupChatPattern.
    When rejected, the step is marked as rejected with the provided reason.
    
    **Request Body:**
    ```json
    {
      "step_id": "step-123",
      "plan_id": "plan-456",
      "session_id": "session-abc-123",
      "approved": true,
      "human_feedback": "Optional feedback or additional context",
      "updated_action": "Optional updated action if modifying the step"
    }
    ```
    
    **Response:**
    Returns execution results if approved, or rejection confirmation if rejected.
    """
    logger.info(
        "API: Processing step approval",
        step_id=feedback.step_id,
        approved=feedback.approved,
        session_id=feedback.session_id
    )

    # Caller must own the plan/step before approving, rejecting or executing it.
    if not feedback.step_id:
        raise HTTPException(status_code=400, detail="step_id is required")
    await assert_step_owner(
        orchestrator.cosmos, feedback.plan_id, feedback.session_id, feedback.step_id, auth.actor.oid
    )

    try:
        result = await orchestrator.handle_step_approval(feedback, actor=auth.actor, assertion=auth.assertion)
        
        logger.info(
            "API: Step approval processed",
            step_id=feedback.step_id,
            success=result.success
        )
        
        return result

    except (StepAlreadyDecidedError, ApprovalMismatchError, ApprovalReplayError, CheckpointConflict, WorkflowBusyError) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        logger.warning(
            "API: Invalid step approval request",
            error_type=type(e).__name__,
            step_id=feedback.step_id
        )
        raise HTTPException(
            status_code=404,
            detail="Step not found or request invalid."
        )
    except Exception as e:
        logger.error(
            "API: Failed to process step approval",
            error_type=type(e).__name__,
            step_id=feedback.step_id
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to process step approval. Check service access and backend logs."
        )


@router.post("/approve_steps", response_model=List[ActionResponse])
async def approve_or_reject_multiple_steps(
    feedbacks: List[HumanFeedback],
    auth: ApprovalContext = Depends(require_approval_context),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Approve or reject multiple steps in bulk.
    
    Processes each step approval independently and returns individual results.
    Failed approvals do not stop processing of remaining steps.
    
    **Request Body:**
    Array of HumanFeedback objects.
    
    **Response:**
    Array of ActionResponse objects, one per step.
    """
    logger.info(
        "API: Processing bulk step approvals",
        count=len(feedbacks)
    )

    results = []

    # Authorize every item up-front so a foreign step aborts the whole batch (no partial execution).
    for feedback in feedbacks:
        if not feedback.step_id:
            raise HTTPException(status_code=400, detail="step_id is required")
        await assert_step_owner(
            orchestrator.cosmos, feedback.plan_id, feedback.session_id, feedback.step_id, auth.actor.oid
        )
    
    for feedback in feedbacks:
        try:
            result = await orchestrator.handle_step_approval(feedback, actor=auth.actor, assertion=auth.assertion)
            results.append(result)
            
        except Exception as e:
            logger.error(
                "API: Failed to process step in bulk approval",
                error_type=type(e).__name__,
                step_id=feedback.step_id
            )
            # Add error result instead of stopping
            results.append(ActionResponse(
                step_id=feedback.step_id,
                plan_id=feedback.plan_id,
                session_id=feedback.session_id,
                success=False,
                error="Step approval failed. Check its status and backend logs.",
            ))
    
    logger.info(
        "API: Bulk approvals processed",
        total=len(feedbacks),
        successful=sum(1 for r in results if r.success)
    )
    
    return results


@router.get(
    "/steps/{session_id}/{plan_id}",
    response_model=List[Step],
    dependencies=[Depends(_owned_plan)],
)
async def get_steps_for_plan(
    session_id: str,
    plan_id: str,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Retrieve all steps for a specific plan.
    
    **Path Parameters:**
    - `session_id`: Session identifier (partition key)
    - `plan_id`: Plan identifier
    
    **Response:**
    Returns list of all steps in the plan with their current status.
    """
    logger.info(
        "API: Retrieving steps for plan",
        plan_id=plan_id,
        session_id=session_id
    )

    try:
        # FinAgentStateRepository.get_steps_by_plan already returns Step instances
        steps = list(await orchestrator.cosmos.get_steps_by_plan(plan_id, session_id))
        
        logger.info(
            "API: Steps retrieved",
            plan_id=plan_id,
            count=len(steps)
        )
        
        return steps

    except Exception as e:
        logger.error(
            "API: Failed to retrieve steps",
            error_type=type(e).__name__,
            plan_id=plan_id
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve steps. Check service access and backend logs."
        )


@router.get(
    "/messages/{session_id}",
    response_model=List[AgentMessage],
    dependencies=[Depends(_owned_session_messages)],
)
async def get_conversation_history(
    session_id: str,
    plan_id: Optional[str] = Query(None, description="Filter by plan ID"),
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Retrieve conversation history for a session.
    
    **Path Parameters:**
    - `session_id`: Session identifier
    
    **Query Parameters:**
    - `plan_id`: Optional plan ID to filter messages
    
    **Response:**
    Returns chronological list of all agent messages in the conversation.
    """
    logger.info(
        "API: Retrieving conversation history",
        session_id=session_id,
        plan_id=plan_id
    )

    try:
        if plan_id:
            messages = await orchestrator.cosmos.get_messages_by_plan(plan_id)
        else:
            messages = await orchestrator.cosmos.get_messages_by_session(session_id)
        
        logger.info(
            "API: Messages retrieved",
            session_id=session_id,
            count=len(messages)
        )
        
        return messages

    except Exception as e:
        logger.error(
            "API: Failed to retrieve messages",
            error_type=type(e).__name__,
            session_id=session_id
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve messages. Check service access and backend logs."
        )


@router.post(
    "/inject_task",
    response_model=Dict[str, Any],
    dependencies=[Depends(require_user_id)],
)
async def inject_task(
    request: Dict[str, Any],
    req: Request,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    session_id, plan_id = request.get("session_id"), request.get("plan_id")
    if not session_id or not plan_id:
        raise HTTPException(status_code=400, detail="session_id and plan_id are required")
    user_id = await require_user_id(req)
    await assert_plan_owner(orchestrator.cosmos, plan_id, session_id, user_id)
    try:
        async with orchestrator.lock_plan(plan_id) as lease:
            return await _inject_task_locked(request, req, orchestrator, lease)
    except WorkflowBusyError as exc:
        raise HTTPException(status_code=409, detail="The plan is already changing") from exc


async def _inject_task_locked(request: Dict[str, Any], req: Request, orchestrator: TaskOrchestrator, lease: Any):
    """
    Inject a new task into an in-progress plan.
    Uses LLM to analyze request, validate capabilities, check duplicates,
    and intelligently position the new task.
    """
    try:
        # Extract request fields
        session_id = request.get("session_id")
        plan_id = request.get("plan_id")
        task_request = request.get("task_request")
        objective = request.get("objective")
        current_steps = request.get("current_steps", [])
        
        logger.info(
            "API: Task injection request received",
            session_id=session_id,
            plan_id=plan_id,
            task_length=len(task_request) if isinstance(task_request, str) else 0
        )
        
        # Validate required fields
        if not all([session_id, plan_id, task_request, objective]):
            raise HTTPException(
                status_code=400,
                detail="Missing required fields: session_id, plan_id, task_request, objective"
            )
        
        # Get authenticated user
        logger.info("API: Getting user authentication")
        user_id = await require_user_id(req)
        # Caller must own the plan before any LLM analysis or step mutation.
        await assert_plan_owner(orchestrator.cosmos, plan_id, session_id, user_id)
        
        if not user_id:
            logger.error("API: No user_principal_id found in headers")
            raise HTTPException(status_code=400, detail="User authentication required")
        
        logger.info("API: User authenticated")
        
        # Initialize TaskInjector
        logger.info("API: Initializing TaskInjector")
        injector = TaskInjector(agent_capabilities=orchestrator.available_agents)
        logger.info("API: TaskInjector initialized successfully")
        
        # Analyze the injection request using LLM
        logger.info("API: Starting LLM analysis of task request")
        try:
            analysis = await injector.analyze_injection_request(
                task_request=task_request,
                objective=objective,
                current_steps=current_steps
            )
        finally:
            await injector.close()
        logger.info("API: LLM analysis returned", analysis_type=type(analysis).__name__)
        
        logger.info(
            "API: Task injection analysis complete",
            action=analysis.get("action"),
            success=analysis.get("success")
        )
        
        # If the task should be added, create and persist it
        if analysis.get("success") and analysis.get("action") == "added":
            analysis["request_text"] = task_request
            # Get the current plan from Cosmos
            logger.info("API: Fetching plan from Cosmos", plan_id=plan_id)
            plan = await orchestrator.cosmos.get_plan(plan_id, session_id)
            
            if not plan:
                raise HTTPException(
                    status_code=404,
                    detail=f"Plan not found: {plan_id}"
                )
            
            logger.info("API: Plan fetched successfully", plan_status=plan.overall_status)
            
            # Verify plan is in progress
            if plan.overall_status != "in_progress":
                return {
                    "success": False,
                    "action": "error",
                    "message": f"Cannot inject task into plan with status: {plan.overall_status}"
                }
            
            # Get the current steps for this plan
            logger.info("API: Fetching steps from Cosmos")
            steps_data = await orchestrator.cosmos.get_steps_by_plan(plan_id, session_id)
            logger.info("API: Steps fetched", step_count=len(steps_data))
            if len(steps_data) != plan.total_steps or any(step.status == StepStatus.EXECUTING for step in steps_data):
                raise HTTPException(status_code=409, detail="Plan requires recovery review before modification")
            
            # Create the new step
            logger.info("API: Creating new step from analysis")
            try:
                new_steps, insert_position = injector.create_new_step(
                    analysis=analysis,
                    current_steps=steps_data,
                    session_id=session_id,
                    plan_id=plan_id,
                    user_id=user_id
                )
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "action": "clarification_needed",
                    "message": "The requested tool parameters could not be verified. Please clarify them.",
                }
            analysis.pop("request_text", None)
            logger.info(
                "API: New steps created",
                step_ids=[step.id for step in new_steps],
                insert_position=insert_position,
                step_count=len(new_steps)
            )
            
            if insert_position <= len(steps_data) and any(
                step.order >= insert_position
                and step.status not in {StepStatus.PLANNED, StepStatus.AWAITING_FEEDBACK, StepStatus.ACTION_REQUESTED}
                for step in steps_data
            ):
                raise HTTPException(status_code=409, detail="Cannot reorder a decided or executing step")
            await lease.begin("plan_injection", session_id=session_id, target_id=plan_id)
            # Handle step reordering if inserting in middle
            if insert_position <= len(steps_data):
                logger.info(
                    "API: Reordering steps for middle insertion",
                    insert_position=insert_position,
                    total_steps=len(steps_data)
                )
                
                # Update orders of all subsequent steps
                for step in steps_data:
                    if step.order >= insert_position:
                        step.order += len(new_steps)
                        await orchestrator.cosmos.update_step(step)
                        logger.info("API: Updated step order", step_id=step.id, new_order=step.order)
            
            # Persist the new step to Cosmos
            for step in new_steps:
                logger.info("API: Persisting new step to Cosmos", step_id=step.id)
                await orchestrator.cosmos.add_step(step)
                logger.info(
                    "API: New step persisted",
                    step_id=step.id,
                    order=step.order,
                    action_length=len(step.action)
                )
            plan.total_steps = len(steps_data) + len(new_steps)
            await orchestrator.cosmos.update_plan(plan)
            updated_steps = await orchestrator.cosmos.get_steps_by_plan(plan_id, session_id)
            if len(updated_steps) != plan.total_steps:
                raise HTTPException(status_code=409, detail="Persisted plan is incomplete")
            await orchestrator.prepare_approval_gates(plan, updated_steps)
            await lease.advance("persisted")
            lease.unsafe = False

            # Add step IDs to response
            analysis["new_step_id"] = new_steps[0].id
            analysis["new_step_ids"] = [step.id for step in new_steps]
            analysis["inserted_at"] = insert_position
        
        return analysis
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "API: Failed to inject task",
            error_type=type(e).__name__,
            session_id=request.get("session_id"),
            plan_id=request.get("plan_id")
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to inject task. Check service access and backend logs."
        )


@router.post(
    "/recalculate_plan_status/{session_id}/{plan_id}",
    dependencies=[Depends(_owned_plan)],
)
async def recalculate_plan_status(
    session_id: str,
    plan_id: str,
    orchestrator: TaskOrchestrator = Depends(get_task_orchestrator)
):
    """
    Manually recalculate and update plan status based on current step statuses.
    Useful for fixing plans that weren't updated with the latest logic.
    """
    try:
        logger.info("API: Manually recalculating plan status", 
                   session_id=session_id, 
                   plan_id=plan_id)
        
        async with orchestrator.lock_plan(plan_id) as lease:
            await lease.begin("status_recalculation", session_id=session_id, target_id=plan_id)
            await orchestrator._update_plan_status_if_complete(plan_id, session_id)
            plan = await orchestrator.cosmos.get_plan(plan_id, session_id)
            await lease.advance("persisted")
            lease.unsafe = False
        
        logger.info("API: Plan status recalculated", 
                   plan_id=plan_id,
                   status=plan.overall_status if plan else None)
        
        return {
            "success": True,
            "plan_id": plan_id,
            "session_id": session_id,
            "overall_status": plan.overall_status if plan else None,
            "message": "Plan status recalculated successfully"
        }
    except WorkflowBusyError as exc:
        raise HTTPException(status_code=409, detail="The plan is already changing") from exc
    except Exception as e:
        logger.error("Failed to recalculate plan status", 
                    error_type=type(e).__name__,
                    plan_id=plan_id,
                    session_id=session_id)
        raise HTTPException(
            status_code=500,
            detail="Failed to recalculate plan status. Check service access and backend logs."
        )
