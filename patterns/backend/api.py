"""
FastAPI Backend for Agent Patterns Frontend

REST API used by the React frontend to run the Microsoft Agent Framework (GA) orchestration patterns.

* Identity: Entra bearer JWT validated against the tenant JWKS (``accelerator_common.identity``). The
  ``x-ms-client-principal*`` headers are never trusted. A dev-only sample user is available only when
  ``ENVIRONMENT=development`` and ``ALLOW_DEV_SAMPLE_USER=true``.
* Persistence: keyless ``accelerator_common.persistence.CosmosStore`` through ``PatternRepository``.
* Telemetry: ``accelerator_common.observability.configure_accelerator_observability``.
* No simulated / canned fallbacks: a pattern that fails is reported as ``failed`` with its real error.
"""

import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from accelerator_common.foundry import ModelAliasResolver
from accelerator_common.identity import (
    AuthenticationError,
    EasyAuthConfig,
    Principal,
    authenticate_headers,
    build_async_credential,
    build_jwks_client,
)
from accelerator_common.persistence import CosmosStore
from accelerator_common.settings import get_settings

from common.runtime import init_observability
from persistence.pattern_repository import PatternRepository
from persistence.persistence_models import PatternExecution, PatternSession
from sequential.sequential import run_sequential_orchestration
from concurrent_pattern.concurrent import run_concurrent_orchestration
from group_chat.group_chat import run_group_chat_orchestration
from handoff.handoff import run_handoff_orchestration
from magentic.magentic import run_magentic_orchestration
from react.react import run_deep_research_orchestration

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# Local convenience only: process environment always wins.
load_dotenv(override=False)


def _resolve_frontend_dist_path() -> Optional[Path]:
    """Attempt to locate the built frontend assets directory."""
    candidates: List[Path] = []

    env_path = os.getenv("FRONTEND_DIST_PATH")
    if env_path:
        candidates.append(Path(env_path))

    current_path = Path(__file__).resolve()
    lineage = [current_path.parent, *current_path.parents]
    for parent in lineage:
        candidates.append(parent / "frontend" / "dist")
        candidates.append(parent / "static")

    seen: set = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if resolved.exists():
            return resolved

    return None


FRONTEND_DIST_DIR = _resolve_frontend_dist_path()
if FRONTEND_DIST_DIR:
    logger.info("Serving patterns frontend from %s", FRONTEND_DIST_DIR)
else:
    logger.warning("Patterns frontend dist directory not found; falling back to API-only responses")


# ----------------------------------------------------------------------------------------
# Models
# ----------------------------------------------------------------------------------------


class PatternRequest(BaseModel):
    pattern: str
    task: str
    session_id: Optional[str] = None
    mode: Optional[str] = None  # deep_research: baseline, reviewer, analyst, private, multimodal, full


class PatternResponse(BaseModel):
    execution_id: str
    status: str
    message: str
    pattern: str


class AgentActivity(BaseModel):
    agent: str
    input: str
    output: str
    timestamp: Optional[str] = None


class ExecutionStatus(BaseModel):
    execution_id: str
    status: str
    progress: float
    current_task: Optional[str] = None
    completed_tasks: List[str] = []
    failed_tasks: List[str] = []
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    duration: Optional[float] = None
    result: Optional[Any] = None
    error: Optional[str] = None
    pattern: Optional[str] = None
    task: Optional[str] = None
    agent_outputs: Optional[List[AgentActivity]] = []


class PatternInfo(BaseModel):
    name: str
    description: str
    icon: str
    agents: List[str]
    example_scenario: str
    use_cases: List[str]


class SystemStatus(BaseModel):
    azure_openai_configured: bool  # name kept for the SPA: Foundry/APIM model access is configured
    agent_framework_available: bool
    endpoint: str
    model: str


# ----------------------------------------------------------------------------------------
# In-memory execution tracking (per process); every entry is owned by one principal
# ----------------------------------------------------------------------------------------

executions: Dict[str, ExecutionStatus] = {}
execution_owners: Dict[str, str] = {}
execution_event_handlers: Dict[str, List] = {}


def add_agent_activity(execution_id: str, activity: AgentActivity) -> None:
    """Add a real agent activity to an execution and notify listeners."""
    execution = executions.get(execution_id)
    if execution is None:
        return
    if execution.agent_outputs is None:
        execution.agent_outputs = []
    execution.agent_outputs.append(activity)
    for handler in execution_event_handlers.get(execution_id, []):
        try:
            handler(execution)
        except Exception:  # a listener must never break the run
            logger.debug("execution handler failed", exc_info=True)


def register_execution_handler(execution_id: str, handler) -> None:
    """Register a handler to receive real-time execution updates."""
    execution_event_handlers.setdefault(execution_id, []).append(handler)


def unregister_execution_handlers(execution_id: str) -> None:
    """Clean up event handlers for an execution."""
    execution_event_handlers.pop(execution_id, None)


# ----------------------------------------------------------------------------------------
# Pattern metadata
# ----------------------------------------------------------------------------------------

PATTERNS = {
    "sequential": PatternInfo(
        name="Sequential",
        description="Structured workflow execution: Strategic Planning → Research → Development → Quality Review",
        icon="🔄",
        agents=["Planner", "Researcher", "Writer", "Reviewer"],
        example_scenario="Digital Transformation Strategy",
        use_cases=[
            "Strategic planning and analysis",
            "Research and development workflows",
            "Content creation pipelines",
            "Quality assurance processes",
        ],
    ),
    "concurrent": PatternInfo(
        name="Concurrent",
        description="Parallel task processing: Multi-dimensional analysis with simultaneous evaluation streams",
        icon="⚡",
        agents=["Summarizer", "ProsCons Analyst", "Risk Assessor"],
        example_scenario="Market Analysis",
        use_cases=[
            "Multi-perspective analysis",
            "Risk assessment workflows",
            "Parallel evaluations",
            "Consensus building",
        ],
    ),
    "group_chat": PatternInfo(
        name="Group Chat",
        description="Collaborative decision-making: Interactive stakeholder consultation and iterative refinement",
        icon="💬",
        agents=["Writer", "Reviewer", "Moderator"],
        example_scenario="Product Launch Planning",
        use_cases=[
            "Collaborative decision making",
            "Stakeholder consultations",
            "Iterative refinement",
            "Team coordination",
        ],
    ),
    "handoff": PatternInfo(
        name="Handoff",
        description="Intelligent task routing: Automated delegation to specialized business units",
        icon="🔀",
        agents=["Router", "Status Agent", "Returns Agent", "Support Agent"],
        example_scenario="Customer Service",
        use_cases=[
            "Customer service routing",
            "Task delegation",
            "Specialist assignments",
            "Workflow automation",
        ],
    ),
    "magentic": PatternInfo(
        name="Magentic",
        description="Strategic project management: Goal-oriented coordination with comprehensive task tracking",
        icon="🎯",
        agents=["Planner", "Researcher", "Writer", "Validator"],
        example_scenario="Technical Support",
        use_cases=[
            "Project management",
            "Goal-oriented coordination",
            "Task tracking",
            "Resource management",
        ],
    ),
    "deep_research": PatternInfo(
        name="Deep Research",
        description="Comprehensive research orchestration: ReAct planning, concurrent search, code analysis, and cited reporting",
        icon="🔬",
        agents=["Planner", "Researcher", "ConcurrentSearch", "Writer", "Analyst", "Reviewer"],
        example_scenario="AI Impact Analysis",
        use_cases=[
            "Comprehensive market research",
            "Technical deep-dives with documentation",
            "Academic research with citations",
            "Multi-source intelligence gathering",
            "Private knowledge discovery",
        ],
    ),
}

PATTERN_FUNCTIONS = {
    "sequential": run_sequential_orchestration,
    "concurrent": run_concurrent_orchestration,
    "group_chat": run_group_chat_orchestration,
    "handoff": run_handoff_orchestration,
    "magentic": run_magentic_orchestration,
    "deep_research": run_deep_research_orchestration,
}

SERVICE_STATUS_PAYLOAD = {"name": "Agent Patterns API", "version": "2.0.0", "status": "running"}


# ----------------------------------------------------------------------------------------
# Authentication (Entra JWT via accelerator_common)
# ----------------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _auth_components() -> Tuple[Optional[EasyAuthConfig], Optional[Any]]:
    try:
        config = EasyAuthConfig.from_env()
    except AuthenticationError:
        return None, None
    return config, build_jwks_client(config)


def _auth_headers(request: Request) -> Dict[str, str]:
    """``Authorization`` bearer, or the EasyAuth token-store access token (validated like any bearer)."""
    headers = dict(request.headers)
    if "authorization" not in headers:
        token = headers.get("x-ms-token-aad-access-token")
        if token:
            return {"authorization": f"Bearer {token}"}
    return headers


async def current_principal(request: Request) -> Principal:
    """FastAPI dependency: the authenticated caller or HTTP 401."""
    config, jwks = _auth_components()
    try:
        return authenticate_headers(_auth_headers(request), config=config, jwks=jwks)
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=f"Authentication required ({exc.reason})") from exc


# ----------------------------------------------------------------------------------------
# App lifecycle
# ----------------------------------------------------------------------------------------

repository: Optional[PatternRepository] = None
_cosmos_store: Optional[CosmosStore] = None
_cosmos_credential: Any = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start telemetry and (when configured) keyless Cosmos persistence."""
    global repository, _cosmos_store, _cosmos_credential
    init_observability(app)

    settings = get_settings()
    database = os.getenv("COSMOS_DB_DATABASE") or settings.cosmos_database
    container = os.getenv("COSMOS_DB_CONTAINER")
    if settings.cosmos_endpoint and container:
        try:
            _cosmos_credential = build_async_credential()
            _cosmos_store = CosmosStore(settings.cosmos_endpoint, database, _cosmos_credential)
            await _cosmos_store.open()
            repository = PatternRepository(_cosmos_store, container)
            logger.info("CosmosDB persistence initialized: %s/%s", database, container)
        except Exception as exc:
            logger.warning("CosmosDB initialization failed (%s); continuing without persistence", type(exc).__name__)
            repository = None
    else:
        logger.info("CosmosDB not configured - running without persistence")

    try:
        yield
    finally:
        if _cosmos_store is not None:
            await _cosmos_store.close()
        if _cosmos_credential is not None and hasattr(_cosmos_credential, "close"):
            await _cosmos_credential.close()
        repository = None


app = FastAPI(
    title="Agent Patterns API",
    description="REST API for Microsoft Agent Framework Orchestration Patterns",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5174", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------------------------------
# Execution
# ----------------------------------------------------------------------------------------


async def execute_pattern_background(
    execution_id: str,
    pattern: str,
    task: str,
    session_id: Optional[str] = None,
    mode: Optional[str] = None,
    user_id: Optional[str] = None,
) -> None:
    """Run a pattern against the live model endpoint, streaming real agent activity into the execution."""
    execution = executions[execution_id]
    start_time = time.time()
    logger.info("Starting execution %s for pattern %s", execution_id, pattern)

    def agent_activity_callback(agent_name: str, agent_input: str, agent_output: str) -> None:
        add_agent_activity(
            execution_id,
            AgentActivity(agent=agent_name, input=agent_input, output=agent_output, timestamp=datetime.now().isoformat()),
        )
        execution.completed_tasks.append(f"{agent_name} completed")
        expected = max(len(PATTERNS[pattern].agents), 1)
        execution.progress = 0.3 + (0.6 * min(len(execution.agent_outputs or []) / expected, 1.0))
        execution.current_task = f"{agent_name} completed"

    try:
        execution.status = "running"
        execution.start_time = datetime.now().isoformat()
        execution.current_task = f"Executing {pattern} workflow"
        execution.progress = 0.3
        execution.agent_outputs = []

        runner = PATTERN_FUNCTIONS[pattern]
        if pattern == "deep_research" and mode:
            outputs = await runner(task=task, mode=mode, agent_callback=agent_activity_callback)
        else:
            outputs = await runner(task, agent_callback=agent_activity_callback)

        # Reconcile: anything the runner returned but the callback did not already report.
        reported = {(a.agent, a.output) for a in (execution.agent_outputs or [])}
        for output in outputs or []:
            if (output["agent"], output["output"]) not in reported:
                add_agent_activity(
                    execution_id,
                    AgentActivity(
                        agent=output["agent"],
                        input=output["input"],
                        output=output["output"],
                        timestamp=output["timestamp"],
                    ),
                )

        if execution.status == "cancelled":
            return
        execution.result = f"Pattern '{pattern}' executed successfully"
        execution.duration = time.time() - start_time
        execution.status = "completed"
        execution.progress = 1.0
        execution.current_task = None
        execution.end_time = datetime.now().isoformat()

        if repository and session_id and user_id:
            try:
                await repository.update_execution(
                    execution_id,
                    session_id,
                    user_id,
                    {
                        "status": "completed",
                        "completed_at": datetime.now(timezone.utc),
                        "execution_time": execution.duration,
                        "progress": 1.0,
                        "result": execution.result,
                        "agent_outputs": [a.model_dump() for a in (execution.agent_outputs or [])],
                    },
                )
            except Exception as exc:
                logger.warning("Failed to persist completion (%s)", type(exc).__name__)

    except Exception as exc:
        logger.exception("Execution %s failed", execution_id)
        execution.status = "failed"
        execution.error = f"{type(exc).__name__}: {exc}"
        execution.end_time = datetime.now().isoformat()
        execution.duration = time.time() - start_time
        if repository and session_id and user_id:
            try:
                await repository.update_execution(
                    execution_id,
                    session_id,
                    user_id,
                    {
                        "status": "failed",
                        "completed_at": datetime.now(timezone.utc),
                        "execution_time": execution.duration,
                        "error_message": execution.error,
                    },
                )
            except Exception as persist_error:
                logger.warning("Failed to persist failure (%s)", type(persist_error).__name__)
    finally:
        unregister_execution_handlers(execution_id)


def _owned_execution(execution_id: str, principal: Principal) -> ExecutionStatus:
    """The caller's execution, else 404 (an unknown id and another user's id are indistinguishable)."""
    if execution_id not in executions or execution_owners.get(execution_id) != principal.oid:
        raise HTTPException(status_code=404, detail="Execution not found")
    return executions[execution_id]


# ----------------------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
async def root():
    """Serve the single-page application shell or fall back to API status."""
    if FRONTEND_DIST_DIR:
        index_file = FRONTEND_DIST_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
    return SERVICE_STATUS_PAYLOAD


@app.get("/health", include_in_schema=False)
async def health():
    """Liveness probe (used by the container HEALTHCHECK)."""
    return {"status": "ok"}


@app.get("/api/status")
async def api_status():
    """API status endpoint for health probes."""
    return SERVICE_STATUS_PAYLOAD


@app.get("/patterns", response_model=List[PatternInfo])
async def get_patterns():
    """Get available orchestration patterns."""
    return list(PATTERNS.values())


@app.get("/patterns/history", response_model=List[ExecutionStatus])
async def get_execution_history(principal: Principal = Depends(current_principal)):
    """Get this caller's execution history from memory."""
    return [e for eid, e in executions.items() if execution_owners.get(eid) == principal.oid]


@app.get("/patterns/history/cosmos")
async def get_cosmos_history(
    session_id: Optional[str] = None,
    limit: int = 50,
    principal: Principal = Depends(current_principal),
):
    """Get this caller's execution history from CosmosDB (never another user's)."""
    if repository is None:
        raise HTTPException(status_code=503, detail="CosmosDB persistence not configured")
    limit = max(1, min(limit, 200))
    try:
        if session_id:
            rows = await repository.get_executions_by_session(session_id, principal.oid)
        else:
            rows = await repository.get_executions_by_user(principal.oid, limit)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to retrieve history ({type(exc).__name__})") from exc

    return [
        {
            "execution_id": e.execution_id,
            "status": e.status,
            "progress": e.progress,
            "pattern": e.pattern,
            "task": e.task,
            "start_time": e.started_at.isoformat() if e.started_at else None,
            "end_time": e.completed_at.isoformat() if e.completed_at else None,
            "duration": e.execution_time,
            "result": e.result,
            "error": e.error_message,
            "agent_outputs": e.agent_outputs,
            "current_task": e.current_task,
            "completed_tasks": e.completed_tasks,
            "failed_tasks": e.failed_tasks,
        }
        for e in rows
    ]


@app.get("/patterns/sessions/cosmos")
async def get_cosmos_sessions(limit: int = 50, principal: Principal = Depends(current_principal)):
    """Get this caller's sessions from CosmosDB."""
    if repository is None:
        raise HTTPException(status_code=503, detail="CosmosDB persistence not configured")
    limit = max(1, min(limit, 200))
    try:
        sessions = await repository.get_all_sessions(principal.oid, limit)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to retrieve sessions ({type(exc).__name__})") from exc
    return [
        {
            "session_id": s.session_id,
            "user_id": s.user_id,
            "created_at": s.created_at.isoformat(),
            "last_active": s.last_active.isoformat(),
            "metadata": s.metadata,
        }
        for s in sessions
    ]


@app.get("/patterns/{pattern_name}", response_model=PatternInfo)
async def get_pattern_details(pattern_name: str):
    """Get details for a specific pattern."""
    if pattern_name not in PATTERNS:
        raise HTTPException(status_code=404, detail="Pattern not found")
    return PATTERNS[pattern_name]


@app.post("/patterns/execute", response_model=PatternResponse)
async def execute_pattern(
    request: PatternRequest,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(current_principal),
):
    """Execute an orchestration pattern."""
    if request.pattern not in PATTERN_FUNCTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown pattern: {request.pattern}")

    execution_id = str(uuid.uuid4())
    user_id = principal.oid
    session_id = request.session_id or str(uuid.uuid4())

    executions[execution_id] = ExecutionStatus(
        execution_id=execution_id,
        status="pending",
        progress=0.0,
        pattern=request.pattern,
        task=request.task,
        agent_outputs=[],
    )
    execution_owners[execution_id] = user_id

    if repository:
        try:
            existing = await repository.get_session(session_id, user_id)
            if existing is None:
                await repository.create_session(
                    PatternSession(session_id=session_id, user_id=user_id, metadata={"pattern": request.pattern})
                )
            else:
                await repository.touch_session(session_id, user_id)
            await repository.create_execution(
                PatternExecution(
                    id=execution_id,
                    execution_id=execution_id,
                    session_id=session_id,
                    user_id=user_id,
                    pattern=request.pattern,
                    task=request.task,
                    status="pending",
                )
            )
        except Exception as exc:
            logger.warning("Failed to persist execution (%s)", type(exc).__name__)

    background_tasks.add_task(
        execute_pattern_background, execution_id, request.pattern, request.task, session_id, request.mode, user_id
    )

    return PatternResponse(
        execution_id=execution_id,
        status="pending",
        message=f"Started execution of {request.pattern} pattern" + (f" (mode: {request.mode})" if request.mode else ""),
        pattern=request.pattern,
    )


@app.get("/patterns/status/{execution_id}", response_model=ExecutionStatus)
async def get_execution_status(execution_id: str, principal: Principal = Depends(current_principal)):
    """Get execution status."""
    return _owned_execution(execution_id, principal)


@app.post("/patterns/cancel/{execution_id}")
async def cancel_execution(execution_id: str, principal: Principal = Depends(current_principal)):
    """Cancel an execution."""
    execution = _owned_execution(execution_id, principal)
    if execution.status in ("pending", "running"):
        execution.status = "cancelled"
        execution.end_time = datetime.now().isoformat()
        execution.current_task = None
    return {"message": "Execution cancelled"}


@app.get("/system/status", response_model=SystemStatus)
async def get_system_status():
    """Model-access configuration status (no secrets: URLs and deployment names only)."""
    settings = get_settings()
    configured = bool(settings.apim_gateway_url or settings.foundry_project_endpoint)

    try:
        import agent_framework  # noqa: F401

        framework_available = True
    except ImportError:
        framework_available = False

    role = os.getenv("PATTERNS_MODEL_ROLE") or "fast"
    try:
        model = ModelAliasResolver().resolve(role)
    except ValueError:
        model = "Not configured"

    return SystemStatus(
        azure_openai_configured=configured,
        agent_framework_available=framework_available,
        endpoint=settings.apim_gateway_url or settings.foundry_project_endpoint or "Not configured",
        model=model,
    )


# Register /api-prefixed aliases so the SPA can continue using the Vite proxy path
def _register_api_alias(path: str, endpoint, methods: list) -> None:
    app.add_api_route(f"/api{path}", endpoint, methods=methods, include_in_schema=False)


_register_api_alias("/patterns", get_patterns, ["GET"])
_register_api_alias("/patterns/history", get_execution_history, ["GET"])
_register_api_alias("/patterns/history/cosmos", get_cosmos_history, ["GET"])
_register_api_alias("/patterns/sessions/cosmos", get_cosmos_sessions, ["GET"])
_register_api_alias("/patterns/{pattern_name}", get_pattern_details, ["GET"])
_register_api_alias("/patterns/execute", execute_pattern, ["POST"])
_register_api_alias("/patterns/status/{execution_id}", get_execution_status, ["GET"])
_register_api_alias("/patterns/cancel/{execution_id}", cancel_execution, ["POST"])
_register_api_alias("/system/status", get_system_status, ["GET"])

# Serve frontend static files (for production)
if FRONTEND_DIST_DIR:

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        """Serve built frontend assets with SPA fallback for client-side routing."""
        safe_root = FRONTEND_DIST_DIR.resolve()
        target_path = (safe_root / full_path).resolve()

        try:
            target_path.relative_to(safe_root)
        except ValueError:
            return SERVICE_STATUS_PAYLOAD

        if target_path.is_file():
            return FileResponse(target_path)

        index_file = safe_root / "index.html"
        if index_file.exists():
            return FileResponse(index_file)

        return SERVICE_STATUS_PAYLOAD


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
