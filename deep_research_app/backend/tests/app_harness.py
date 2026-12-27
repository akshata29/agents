"""Shared harness for the Deep Research route / WebSocket / task / pipeline tests - UNIT-TEST DOUBLES.

Real here: the FastAPI ``app`` with every route and the shared authentication dependency, the real
``ResearchRepository`` / ``FileHandler`` / ``DocumentResearchService`` / ``ResearchOrchestrator`` and the GA
``Agent`` objects behind ``ResearchRuntime``.

Doubles here: Cosmos (the in-memory ``_FakeStore`` of ``test_research_repository``), Blob Storage
(``FakeBlobService``), Document Intelligence (a recording stub), the chat model (a local function) and - where a
test wants web results - Tavily (``httpx.MockTransport``). A passing test is NOT evidence about Azure services,
about model quality or about a deployed app.

The app's lifespan is replaced by a no-op while a test runs: the real lifespan rebuilds every service from the
environment and would overwrite the doubles patched in here.
"""

from __future__ import annotations

import contextlib
import functools
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import pytest
from conftest import make_fake_chat_client, make_runtime, scripted_reply
from fastapi.testclient import TestClient
from starlette.datastructures import State
from test_file_services import CONTAINER, FakeBlobService, _FakeDocumentIntelligence, _upload
from test_research_repository import STATE, _Account, account, make_state_only_repo, run_doc  # noqa: F401

from app import main as main_module
from app.maf import AgentRegistry, ResearchOrchestrator, Settings
from app.routers import files as files_router
from app.services.document_intelligence_service import DocumentIntelligenceService
from app.services.document_research_service import DocumentResearchService
from app.services.file_handler import FileHandler
from app.services.tavily_search_service import TavilySearchService

#: ``sample_user()`` of the shared identity module: the local-development caller (see ``conftest.dev_auth``).
DEV_USER_ID = "00000000-0000-0000-0000-000000000001"

#: The real background task functions, captured before any fixture replaces them on the module.
REAL_GRAPH_TASK = main_module.execute_maf_workflow_research_task
REAL_CODE_TASK = main_module.execute_code_based_research


@dataclass
class Scheduled:
    """What ``/api/research/start`` handed to the (replaced) background task functions."""

    graph: List[tuple] = field(default_factory=list)
    code: List[tuple] = field(default_factory=list)


@dataclass
class Wiring:
    """Every service of the app, built over the doubles and installed on ``app.main``."""

    account: _Account
    blobs: FakeBlobService
    repository: Any
    model: Any
    runtime: Any
    registry: AgentRegistry
    orchestrator: ResearchOrchestrator
    file_handler: FileHandler
    doc_intelligence: DocumentIntelligenceService
    di_client: _FakeDocumentIntelligence
    tavily: TavilySearchService
    doc_research: DocumentResearchService
    scheduled: Scheduled
    client: Optional[TestClient] = None

    def state_docs(self, data_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """The documents of the Deep Research state container (optionally one ``data_type``)."""
        return [d for d in self.account.docs(STATE) if data_type is None or d.get("data_type") == data_type]

    def call(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run an async callable on the app's own event loop (needs the ``env`` fixture's client)."""
        assert self.client is not None and self.client.portal is not None, "no client: use the env fixture"
        return self.client.portal.call(functools.partial(function, *args, **kwargs))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def wire(
    monkeypatch: pytest.MonkeyPatch,
    account_: _Account,
    *,
    reply: Callable[..., str] = scripted_reply,
    tavily: Optional[TavilySearchService] = None,
    replace_tasks: bool = True,
) -> Wiring:
    """Build every service over the doubles and install them on ``app.main`` (restored after the test)."""
    model = make_fake_chat_client(reply)
    runtime = make_runtime(client=model)
    repository = make_state_only_repo()
    blobs = FakeBlobService()
    file_handler = FileHandler(
        repository=repository,
        azure_blob_storage_name="account",
        azure_storage_container=CONTAINER,
        blob_service_client=blobs,
    )
    di_client = _FakeDocumentIntelligence(None)
    doc_intelligence = DocumentIntelligenceService("https://di.invalid", client=di_client)
    tavily = tavily or TavilySearchService(api_key=None, web_fallback_enabled=False)
    doc_research = DocumentResearchService(file_handler, tavily)
    registry = AgentRegistry()
    orchestrator = ResearchOrchestrator(Settings(), agent_registry=registry)
    scheduled = Scheduled()

    monkeypatch.setattr(main_module, "agent_registry", registry)
    monkeypatch.setattr(main_module, "orchestrator", orchestrator)
    monkeypatch.setattr(main_module, "research_runtime", runtime)
    monkeypatch.setattr(main_module, "tavily_service", tavily)
    monkeypatch.setattr(main_module, "repository", repository)
    monkeypatch.setattr(main_module, "active_executions", {})
    monkeypatch.setattr(main_module, "websocket_connections", {})
    monkeypatch.setattr(main_module, "file_handler", file_handler)
    monkeypatch.setattr(main_module, "doc_intelligence", doc_intelligence)
    monkeypatch.setattr(main_module, "doc_research_service", doc_research)
    state = State()
    state.research_repository = repository
    state.file_handler = file_handler
    # A fresh ``app.state`` per test (restored afterwards): ``monkeypatch`` cannot undo ``State`` attribute writes.
    monkeypatch.setattr(main_module.app, "state", state)
    monkeypatch.setattr(files_router, "_file_handler", file_handler)
    monkeypatch.setattr(files_router, "_doc_intelligence", doc_intelligence)

    if replace_tasks:
        # ``/start`` queues one of these; Starlette's test client would run a real one synchronously.
        async def graph_double(*args: Any) -> None:
            scheduled.graph.append(args)

        async def code_double(*args: Any) -> None:
            scheduled.code.append(args)

        monkeypatch.setattr(main_module, "execute_maf_workflow_research_task", graph_double)
        monkeypatch.setattr(main_module, "execute_code_based_research", code_double)

    return Wiring(
        account=account_, blobs=blobs, repository=repository, model=model, runtime=runtime, registry=registry,
        orchestrator=orchestrator, file_handler=file_handler, doc_intelligence=doc_intelligence,
        di_client=di_client, tavily=tavily, doc_research=doc_research, scheduled=scheduled,
    )


@contextlib.asynccontextmanager
async def _no_lifespan(_app: Any):
    yield


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, account: _Account):  # noqa: F811 - the fixture is imported
    """The whole app over the doubles, with an HTTP/WebSocket client sharing ONE event loop for the test."""
    wiring = wire(monkeypatch, account)
    monkeypatch.setattr(main_module.app.router, "lifespan_context", _no_lifespan)
    with TestClient(main_module.app) as client:
        wiring.client = client
        wiring.call(main_module.setup_research_agents, wiring.registry, wiring.runtime)
        yield wiring


@pytest.fixture
def task_env(monkeypatch: pytest.MonkeyPatch, account: _Account):  # noqa: F811 - the fixture is imported
    """The services only (no HTTP client, real task functions): for tests that ``await`` the task functions."""
    return wire(monkeypatch, account, replace_tasks=False)


async def store_document(
    wiring: Wiring,
    *,
    file_id: str = "doc-1",
    user: str = DEV_USER_ID,
    session: str = "s-docs",
    text: str = "Grid-scale storage revenue grew 12% year over year according to the uploaded report.",
    filename: str = "report.txt",
) -> Any:
    """Store a processed document exactly as the upload flow does (real ``FileHandler`` over the doubles)."""
    await wiring.file_handler.ensure_session(session, user)
    await wiring.file_handler.save_upload(_upload(filename, text.encode("utf-8")), session, file_id, user)
    return await wiring.file_handler.save_markdown_content(
        file_id, text, {"word_count": len(text.split()), "page_count": 1}
    )


def put_execution(
    execution_id: str,
    *,
    user: Optional[str] = DEV_USER_ID,
    status: str = "running",
    topic: str = "Topic",
    run_id: Optional[str] = None,
    session_id: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Insert an in-memory execution record shaped like the one ``/api/research/start`` creates."""
    record: Dict[str, Any] = {
        "id": execution_id,
        "status": status,
        "start_time": "2026-01-01T00:00:00+00:00",
        "request": {"topic": topic, "depth": "quick"},
        "progress": 0.0,
        "current_task": "Initializing...",
        "completed_tasks": [],
        "failed_tasks": [],
        "user_id": user,
        "session_id": session_id,
        "run_id": run_id,
        "metadata": {"topic": topic, "execution_mode": "maf-workflow"},
    }
    record.update(extra)
    main_module.active_executions[execution_id] = record
    return record


def start_body(**overrides: Any) -> Dict[str, Any]:
    """A valid ``/api/research/start`` request body (the cheapest depth)."""
    body: Dict[str, Any] = {"topic": "Market structure of grid-scale storage", "depth": "quick"}
    body.update(overrides)
    return body
