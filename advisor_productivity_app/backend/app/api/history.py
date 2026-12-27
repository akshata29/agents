"""Session history endpoints (owner-scoped reads over the shared keyless Cosmos store).

* The caller is the authenticated principal; the former ``user_id`` query parameter is ignored (it was spoofable and
  is not an identity). Another owner's session is indistinguishable from a missing one (404).
* Records contain **redacted** transcripts only (the repository refuses anything else in a production-like process).
* The history container is provisioned by infrastructure (``accelerator_state`` / ``advisor_sessions``); nothing here
  creates a database or container. Without a configured store the routes answer 503 ``persistence_unavailable``.
"""

from __future__ import annotations

import contextlib
from typing import Dict, Iterator, List, Optional

import structlog
from azure.core.exceptions import AzureError
from fastapi import APIRouter, Depends, Query

from ..auth import require_user
from ..errors import InvalidRequest, PersistenceUnavailable, SessionNotFound, http_errors
from ..models.ids import validate_session_id
from ..models.persistence_models import AdvisorSession, SessionSearchResult
from ..persistence.advisor_repository import AdvisorSessionRepository
from ..runtime import get_runtime
from ..services.orchestration_service import peek_service

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/history", tags=["history"], dependencies=[Depends(require_user)])


def get_repository() -> AdvisorSessionRepository:
    """The session repository, or an explicit 503 when persistence is not configured."""
    repository = get_runtime().repository
    if repository is None:
        raise PersistenceUnavailable("not_configured")
    return repository


def _clean_id(session_id: str) -> str:
    try:
        return validate_session_id(session_id)
    except ValueError:
        raise InvalidRequest("invalid_session_id") from None


@contextlib.contextmanager
def _storage_errors() -> Iterator[None]:
    """A data-plane failure (network, auth, throttling ...) becomes 503 ``persistence_unavailable`` - never its text."""
    try:
        yield
    except AzureError as exc:
        logger.error("advisor.history.storage_error", error_type=type(exc).__name__)
        raise PersistenceUnavailable("storage_error") from None


@router.get("/sessions", response_model=List[SessionSearchResult])
async def get_sessions(
    status: Optional[str] = Query(
        None, pattern="^(active|completed|archived)$", description="Filter by status (active, completed, archived)"
    ),
    limit: int = Query(50, ge=1, le=100, description="Maximum number of sessions to return"),
    owner: str = Depends(require_user),
    repository: AdvisorSessionRepository = Depends(get_repository),
) -> List[SessionSearchResult]:
    """The caller's sessions as lightweight summaries (no transcript content), newest first."""
    with http_errors("history.list_failed"), _storage_errors():
        sessions = await repository.get_all_sessions(owner, limit=limit, status=status)
        logger.info("advisor.history.listed", count=len(sessions), status=status)
        return sessions


@router.get("/sessions/{session_id}", response_model=AdvisorSession)
async def get_session(
    session_id: str,
    owner: str = Depends(require_user),
    repository: AdvisorSessionRepository = Depends(get_repository),
) -> AdvisorSession:
    """The caller's complete (redacted) session record. 404 when it is missing or belongs to someone else."""
    with http_errors("history.read_failed"), _storage_errors():
        session = await repository.get_session(_clean_id(session_id), owner)
        if session is None:
            raise SessionNotFound()
        return session


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    owner: str = Depends(require_user),
    repository: AdvisorSessionRepository = Depends(get_repository),
) -> Dict[str, str]:
    """Delete the caller's persisted session (and drop its in-memory copy once the session has ended)."""
    with http_errors("history.delete_failed"), _storage_errors():
        clean = _clean_id(session_id)
        if not await repository.delete_session(clean, owner):
            raise SessionNotFound()
        service = peek_service()
        if service is not None:
            live = service.find_state(owner, clean)
            if live is not None and live.status == "ended":
                service.discard(owner, clean)
        logger.info("advisor.history.deleted", session_id=clean)
        return {"message": f"Session {clean} deleted successfully"}


@router.post("/sessions/{session_id}/archive")
async def archive_session(
    session_id: str,
    owner: str = Depends(require_user),
    repository: AdvisorSessionRepository = Depends(get_repository),
) -> Dict[str, str]:
    """Archive the caller's session (status ``archived``)."""
    with http_errors("history.archive_failed"), _storage_errors():
        clean = _clean_id(session_id)
        if not await repository.archive_session(clean, owner):
            raise SessionNotFound()
        logger.info("advisor.history.archived", session_id=clean)
        return {"message": f"Session {clean} archived successfully"}


__all__ = ["archive_session", "delete_session", "get_repository", "get_session", "get_sessions", "router"]
