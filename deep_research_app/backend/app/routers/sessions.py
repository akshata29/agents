"""
Sessions API Router for Deep Research Application

Handles session history and research run retrieval endpoints.
All endpoints require authentication (``current_principal``) and only ever return the caller's own sessions
and runs: ownership is checked against the *stored* resource (``assert_owner``), never against client input.

Session/run documents live in the Deep Research Cosmos state container behind ``ResearchRepository``
(``app.state.research_repository``, installed by the application lifespan). Error details are fixed text -
never exception text, topics or report content.
"""

from contextlib import contextmanager
from typing import Iterator, List, Optional

import structlog
from azure.core.exceptions import AzureError
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict

from accelerator_common.identity.easy_auth import Principal

from ..auth import assert_owner, current_principal, principal_user_id
from ..models.persistence_models import ResearchRun, ResearchSession, new_session_id, session_document_id
from ..persistence.research_repository import PersistenceUnavailableError, ResearchRepository

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


def get_repository(request: Request) -> ResearchRepository:
    """Dependency: the application's research repository, or an honest 503 when persistence is not configured."""
    repository = getattr(request.app.state, "research_repository", None)
    if repository is None:
        raise HTTPException(status_code=503, detail="Persistence is not configured")
    return repository


@contextmanager
def _guarded(operation: str, failure_detail: str) -> Iterator[None]:
    """Translate infrastructure failures into fixed, content-free HTTP errors (the type is logged)."""
    try:
        yield
    except HTTPException:
        raise
    except PersistenceUnavailableError as exc:
        logger.error(operation, outcome="persistence_unavailable", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Persistence is not configured") from None
    except AzureError as exc:
        logger.error(operation, outcome="persistence_error", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Persistence is temporarily unavailable") from None
    except Exception as exc:
        logger.error(operation, outcome="failed", error_type=type(exc).__name__)
        raise HTTPException(status_code=500, detail=failure_detail) from None


class SessionWithDetails(BaseModel):
    """Session with enriched research run details for display."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    session_id: str
    user_id: str
    created_at: str
    last_active: str
    # Enriched fields from research runs
    latest_topic: Optional[str] = None
    latest_depth: Optional[str] = None
    latest_execution_mode: Optional[str] = None
    run_count: int = 0
    latest_status: Optional[str] = None
    total_execution_time: float = 0.0
    total_sources_analyzed: int = 0


class RunSummary(BaseModel):
    """Summary of a research run."""

    run_id: str
    topic: str
    depth: str
    execution_mode: str
    status: str
    started_at: str
    completed_at: Optional[str] = None
    execution_time: Optional[float] = None
    progress: float = 0.0
    sources_analyzed: int = 0
    has_report: bool = False
    summary: Optional[str] = None


def _run_summary(run: ResearchRun) -> RunSummary:
    return RunSummary(
        run_id=run.run_id,
        topic=run.topic,
        depth=run.depth,
        execution_mode=run.execution_mode,
        status=run.status,
        started_at=run.started_at.isoformat(),
        completed_at=run.completed_at.isoformat() if run.completed_at else None,
        execution_time=run.execution_time,
        progress=run.progress,
        sources_analyzed=run.sources_analyzed,
        has_report=bool(run.research_report),
        summary=run.summary,
    )


@router.post("/create", response_model=ResearchSession)
async def create_session(
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Create a new research session for the authenticated user.

    This should be called when user starts a new research workflow.
    """
    user_id = principal_user_id(principal)
    logger.info("Creating new session")

    with _guarded("Failed to create session", "Failed to create session"):
        session_id = new_session_id()
        session = ResearchSession(id=session_document_id(session_id), session_id=session_id, user_id=user_id)
        await repository.create_session(session)

        logger.info("Session created", session_id=session.session_id)
        return session


# NOTE: the static routes (``/topic/{topic}``, ``/user/history``) are declared before the ``/{session_id}``
# routes so that a session id or topic such as ``runs`` can never be shadowed by a parameterised route.


@router.get("", response_model=List[SessionWithDetails])
async def list_sessions(
    limit: int = Query(50, ge=1, le=200, description="Maximum number of sessions to return"),
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get all research sessions for the authenticated user with enriched details.

    Returns sessions ordered by most recent first, with summary information
    about research runs in each session.
    """
    user_id = principal_user_id(principal)
    logger.info("Listing sessions", limit=limit)

    with _guarded("Failed to list sessions", "Failed to retrieve sessions"):
        # Get sessions filtered by authenticated user
        sessions = await repository.get_all_sessions(user_id=user_id, limit=limit)

        # Enrich each session with research run details
        enriched_sessions = []
        for session in sessions:
            runs = await repository.get_runs_by_session(session.session_id)

            latest_topic = None
            latest_depth = None
            latest_execution_mode = None
            latest_status = None
            total_execution_time = 0.0
            total_sources_analyzed = 0

            if runs:
                latest_run = runs[0]  # Already sorted DESC by started_at
                latest_topic = latest_run.topic
                latest_depth = latest_run.depth
                latest_execution_mode = latest_run.execution_mode
                latest_status = latest_run.status

                # Sum execution times and sources
                total_execution_time = sum(r.execution_time for r in runs if r.execution_time)
                total_sources_analyzed = sum(r.sources_analyzed for r in runs)

            enriched_sessions.append(
                SessionWithDetails(
                    id=session.id,
                    session_id=session.session_id,
                    user_id=session.user_id,
                    created_at=session.created_at.isoformat(),
                    last_active=session.last_active.isoformat(),
                    latest_topic=latest_topic,
                    latest_depth=latest_depth,
                    latest_execution_mode=latest_execution_mode,
                    run_count=len(runs),
                    latest_status=latest_status,
                    total_execution_time=round(total_execution_time, 2),
                    total_sources_analyzed=total_sources_analyzed,
                )
            )

        logger.info("Sessions listed", count=len(enriched_sessions))
        return enriched_sessions


@router.get("/topic/{topic}", response_model=List[RunSummary])
async def get_runs_by_topic(
    topic: str,
    limit: int = Query(20, ge=1, le=200, description="Maximum number of runs to return"),
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get all research runs for a specific topic for the authenticated user.

    Useful for viewing research history on a particular subject.
    """
    user_id = principal_user_id(principal)
    logger.info("Getting runs by topic", topic_length=len(topic), limit=limit)

    with _guarded("Failed to get runs by topic", "Failed to retrieve runs"):
        runs = await repository.get_runs_by_topic(topic, user_id=user_id, limit=limit)
        run_summaries = [_run_summary(run) for run in runs]

        logger.info("Runs by topic retrieved", count=len(run_summaries))
        return run_summaries


@router.get("/user/history", response_model=List[RunSummary])
async def get_user_history(
    limit: int = Query(50, ge=1, le=200, description="Maximum number of runs to return"),
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get complete research history for the authenticated user.

    Returns all research runs ordered by most recent first.
    """
    user_id = principal_user_id(principal)
    logger.info("Getting user history", limit=limit)

    with _guarded("Failed to get user history", "Failed to retrieve history"):
        runs = await repository.get_runs_by_user(user_id, limit=limit)
        run_summaries = [_run_summary(run) for run in runs]

        logger.info("User history retrieved", count=len(run_summaries))
        return run_summaries


@router.get("/{session_id}", response_model=ResearchSession)
async def get_session(
    session_id: str,
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get a specific session by ID.

    Only returns the session if it belongs to the authenticated user.
    """
    logger.info("Getting session", session_id=session_id)

    with _guarded("Failed to get session", "Failed to retrieve session"):
        session = await repository.get_session(session_id)
        return assert_owner(session, principal, what="Session")


@router.get("/{session_id}/runs", response_model=List[RunSummary])
async def get_session_runs(
    session_id: str,
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get all research runs for a specific session.

    Only returns runs if the session belongs to the authenticated user.
    """
    logger.info("Getting session runs", session_id=session_id)

    with _guarded("Failed to get session runs", "Failed to retrieve runs"):
        # First verify session belongs to user
        assert_owner(await repository.get_session(session_id), principal, what="Session")

        runs = await repository.get_runs_by_session(session_id)
        return [_run_summary(run) for run in runs]


@router.get("/{session_id}/runs/{run_id}", response_model=ResearchRun)
async def get_run_details(
    session_id: str,
    run_id: str,
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Get complete details of a specific research run.

    Includes full execution details, research report, and metadata.
    Only accessible if the run belongs to the authenticated user's session.
    """
    logger.info("Getting run details", run_id=run_id, session_id=session_id)

    with _guarded("Failed to get run details", "Failed to retrieve run"):
        # Verify session belongs to user
        assert_owner(await repository.get_session(session_id), principal, what="Session")

        run = await repository.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")

        # Verify run belongs to this session (and to the caller)
        if run.session_id != session_id:
            raise HTTPException(status_code=404, detail="Run not found in this session")
        return assert_owner(run, principal, what="Run")


@router.delete("/{session_id}")
async def delete_session(
    session_id: str,
    request: Request,
    principal: Principal = Depends(current_principal),
    repository: ResearchRepository = Depends(get_repository),
):
    """
    Delete a session and all its associated research runs and uploaded documents.

    This will permanently remove:
    - The session document
    - All research runs within the session
    - The session's document metadata and (best effort) its stored files

    Requires user authentication and ownership verification.
    """
    logger.info("Deleting session", session_id=session_id)

    with _guarded("Failed to delete session", "Failed to delete session"):
        # First, verify the session exists and belongs to the user
        assert_owner(await repository.get_session(session_id), principal, what="Session")

        # Delete the session and all its runs / document metadata
        await repository.delete_session(session_id)

        # Best-effort removal of the stored originals / extracted markdown (never fails the request)
        file_handler = getattr(request.app.state, "file_handler", None)
        if file_handler is not None:
            await file_handler.delete_session_files(session_id)

        logger.info("Session deleted successfully", session_id=session_id)
        return {"message": f"Session {session_id} deleted successfully"}
