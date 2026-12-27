"""Persistence models for Deep Research sessions and runs (Cosmos DB documents).

Both models are stored in one container (partition key ``/session_id``) and are told apart by the closed
``data_type`` discriminator (``session`` / ``research_run``). Timestamps are timezone-aware UTC. Documents
written by the previous implementation carry *naive* UTC timestamps; they are read as UTC so old and new
rows compare and serialise consistently.
"""

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

# A client-chosen session id becomes a Cosmos partition-key value and part of a Blob name, so it is
# restricted to a conservative alphabet and length (the frontend generates ``session-<epoch ms>``).
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def utc_now() -> datetime:
    """Timezone-aware ``now`` in UTC (replaces the deprecated naive ``datetime.utcnow``)."""
    return datetime.now(timezone.utc)


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Treat a naive datetime as UTC (legacy rows) and normalise aware ones to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def new_session_id() -> str:
    """A server-generated, unguessable session id."""
    return f"session-{uuid4().hex}"


def is_valid_session_id(value: Any) -> bool:
    return isinstance(value, str) and SESSION_ID_PATTERN.fullmatch(value) is not None


def session_document_id(session_id: str) -> str:
    """Deterministic document id so that two concurrent first requests cannot create two session rows."""
    return f"session:{session_id}"


class ResearchSession(BaseModel):
    """Represents a deep research session."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(default_factory=lambda: str(uuid4()))
    data_type: str = Field(default="session")
    session_id: str
    user_id: str
    created_at: datetime = Field(default_factory=utc_now)
    last_active: datetime = Field(default_factory=utc_now)
    metadata: Optional[Dict[str, Any]] = None

    @field_validator("created_at", "last_active")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return as_utc(value)


class ResearchRun(BaseModel):
    """Represents a single deep research execution run."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(default_factory=lambda: str(uuid4()))
    data_type: str = Field(default="research_run")

    # Identifiers
    run_id: str  # Execution ID from the workflow
    session_id: str
    user_id: str

    # Research parameters
    topic: str
    depth: str = "comprehensive"
    max_sources: int = 10
    include_citations: bool = True
    execution_mode: str = "maf-workflow"  # maf-workflow or code ("workflow" is a legacy alias of maf-workflow)

    # Execution status
    status: str = "running"  # running, completed, failed, cancelled
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: Optional[datetime] = None
    execution_time: Optional[float] = None  # in seconds

    # Progress tracking
    progress: float = 0.0
    current_task: Optional[str] = None
    completed_tasks: List[str] = Field(default_factory=list)
    failed_tasks: List[str] = Field(default_factory=list)
    total_tasks: int = 0

    # Results and outputs
    research_report: Optional[str] = None  # Final report markdown
    summary: Optional[str] = None
    sources_analyzed: int = 0
    citations: List[Dict[str, Any]] = Field(default_factory=list)

    # Technical details
    orchestration_pattern: Optional[str] = None
    framework: Optional[str] = None  # Framework name
    workflow_engine: Optional[str] = None  # Workflow engine type
    workflow_graph: Optional[Dict[str, Any]] = None  # For the MAF workflow
    task_results: Dict[str, Any] = Field(default_factory=dict)  # Results from each task
    result_sections: Optional[Dict[str, Any]] = None  # Canonical research outputs (plan, report, etc.)
    execution_details: Optional[Dict[str, Any]] = None  # Complete execution monitor details (tasks, outputs, timeline)

    # Error handling (a sanitised, content-free message; never raw provider text)
    error_message: Optional[str] = None

    # Metadata
    metadata: Optional[Dict[str, Any]] = None

    @field_validator("started_at")
    @classmethod
    def _started_utc(cls, value: datetime) -> datetime:
        return as_utc(value)

    @field_validator("completed_at")
    @classmethod
    def _completed_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        return as_utc(value)
