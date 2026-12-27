"""C-03R: authentication + plan/session ownership on the remaining legacy finagent routes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.task_models import AgentType, Plan, PlanStatus, PlanWithSteps, Step, StepStatus
from app.routers import orchestration as orch_router
from auth_test_utils import bearer_headers, configure_test_auth
from durable_test_utils import LeaseDouble

OWNER = "user-owner"
OTHER = "user-other"
PLAN_ID = "plan-1"
SESSION_ID = "sess-1"


def _headers(user: str) -> Dict[str, str]:
    return bearer_headers(user)


def _real_plan() -> Plan:
    return Plan(
        id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER, initial_goal="analyze MSFT",
        overall_status=PlanStatus.IN_PROGRESS, total_steps=2, ticker="MSFT",
    )


def _real_step(step_id: str, status: StepStatus) -> Step:
    return Step(
        id=step_id, plan_id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER,
        action="a", agent=list(AgentType)[0], status=status,
    )


class _FakeCosmos:
    def __init__(self) -> None:
        # real pydantic instances, matching FinAgentStateRepository return types
        self.plan = _real_plan()
        self.session = SimpleNamespace(session_id=SESSION_ID, user_id=OWNER)
        self.deleted: List[str] = []
        self.step_reads = 0
        self.message_reads = 0

    async def get_plan(self, plan_id: str, session_id: str | None = None):
        return self.plan if plan_id == PLAN_ID else None

    async def get_session(self, session_id: str):
        return self.session if session_id == SESSION_ID else None

    async def get_plan_by_session(self, session_id: str):
        return self.plan if session_id == SESSION_ID else None

    async def get_steps_by_plan(self, plan_id: str, session_id: str | None = None):
        self.step_reads += 1
        return [
            _real_step("step-1", StepStatus.COMPLETED),
            _real_step("step-2", StepStatus.PLANNED),
        ]

    async def get_messages_by_session(self, session_id: str):
        self.message_reads += 1
        return []

    async def get_messages_by_plan(self, plan_id: str):
        self.message_reads += 1
        return []

    async def delete_session(self, session_id: str) -> None:
        self.deleted.append(session_id)


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.cosmos = _FakeCosmos()
        self.available_agents = {}
        self.created: List[Any] = []
        self.recalculated: List[str] = []

    @asynccontextmanager
    async def lock_plan(self, _plan_id):
        yield LeaseDouble()

    async def create_plan_from_objective(self, input_task: Any):
        self.created.append(input_task)
        return await self.get_plan_with_steps(PLAN_ID, input_task.session_id or SESSION_ID)

    async def _update_plan_status_if_complete(self, plan_id: str, session_id: str) -> None:
        self.recalculated.append(plan_id)

    async def get_plan_with_steps(self, plan_id: str, session_id: str):
        step = Step(
            id="step-1", plan_id=plan_id, session_id=session_id, user_id=OWNER,
            action="a", agent=list(AgentType)[0],
        )
        return PlanWithSteps(
            id=plan_id, session_id=session_id, user_id=OWNER, initial_goal="g", summary=None,
            overall_status=PlanStatus.IN_PROGRESS, human_clarification_request=None,
            human_clarification_response=None, total_steps=1, completed_steps=0, failed_steps=0,
            timestamp=datetime.utcnow(), steps=[step],
        )


@pytest.fixture()
def orchestrator() -> _FakeOrchestrator:
    return _FakeOrchestrator()


@pytest.fixture()
def client(orchestrator: _FakeOrchestrator, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("ALLOW_DEV_SAMPLE_USER", raising=False)
    configure_test_auth(monkeypatch)

    class _NoInjector:
        def __init__(self, *a: Any, **k: Any) -> None:
            raise AssertionError("TaskInjector must not run for unauthorised callers")

    monkeypatch.setattr(orch_router, "TaskInjector", _NoInjector)
    app = FastAPI()
    app.include_router(orch_router.router)
    app.dependency_overrides[orch_router.get_task_orchestrator] = lambda: orchestrator
    return TestClient(app)


_INJECT = {
    "session_id": SESSION_ID, "plan_id": PLAN_ID, "task_request": "t", "objective": "o",
    "current_steps": [],
}
_INPUT = {"description": "analyze MSFT", "session_id": SESSION_ID}

# (method, url, json body) for every guarded route
_ROUTES = [
    ("POST", "/api/input_task", _INPUT),
    ("GET", f"/api/plans/{SESSION_ID}/{PLAN_ID}", None),
    ("GET", "/api/tasks", None),
    ("GET", "/api/history", None),
    ("DELETE", f"/api/sessions/{SESSION_ID}", None),
    ("GET", f"/api/plans/{SESSION_ID}", None),
    ("GET", f"/api/steps/{SESSION_ID}/{PLAN_ID}", None),
    ("GET", f"/api/messages/{SESSION_ID}", None),
    ("GET", f"/api/messages/{SESSION_ID}?plan_id={PLAN_ID}", None),
    ("POST", "/api/inject_task", _INJECT),
    ("POST", f"/api/recalculate_plan_status/{SESSION_ID}/{PLAN_ID}", None),
]
# routes that must return 403 for a foreign caller (/tasks and /history are scoped to the caller)
_OWNED_ROUTES = [r for r in _ROUTES if r[1] not in ("/api/tasks", "/api/history")]


@pytest.mark.parametrize("method,url,body", _ROUTES)
def test_unauthenticated_is_401(
    client: TestClient, orchestrator: _FakeOrchestrator, method: str, url: str, body: Any
) -> None:
    resp = client.request(method, url, json=body)
    assert resp.status_code == 401
    assert orchestrator.cosmos.deleted == []
    assert orchestrator.created == []
    assert orchestrator.recalculated == []
    assert orchestrator.cosmos.step_reads == 0
    assert orchestrator.cosmos.message_reads == 0


@pytest.mark.parametrize("method,url,body", _OWNED_ROUTES)
def test_cross_user_is_403_and_has_no_side_effects(
    client: TestClient, orchestrator: _FakeOrchestrator, method: str, url: str, body: Any
) -> None:
    resp = client.request(method, url, json=body, headers=_headers(OTHER))
    assert resp.status_code == 403
    assert orchestrator.cosmos.deleted == []
    assert orchestrator.created == []
    assert orchestrator.recalculated == []
    assert orchestrator.cosmos.step_reads == 0
    assert orchestrator.cosmos.message_reads == 0


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", "/api/plans/missing/missing"),
        ("GET", "/api/steps/missing/missing"),
        ("GET", "/api/messages/missing"),
        ("DELETE", "/api/sessions/missing"),
        ("POST", "/api/recalculate_plan_status/missing/missing"),
    ],
)
def test_unknown_resource_is_404(client: TestClient, method: str, url: str) -> None:
    assert client.request(method, url, headers=_headers(OWNER)).status_code == 404


def test_list_plans_rejects_spoofed_user_id_query(client: TestClient) -> None:
    resp = client.get(f"/api/plans/{SESSION_ID}?user_id={OWNER}", headers=_headers(OTHER))
    assert resp.status_code == 403


def test_owner_can_read_plan_messages_and_recalculate(
    client: TestClient, orchestrator: _FakeOrchestrator
) -> None:
    h = _headers(OWNER)
    assert client.get(f"/api/plans/{SESSION_ID}/{PLAN_ID}", headers=h).status_code == 200
    assert client.get(f"/api/messages/{SESSION_ID}", headers=h).status_code == 200
    assert client.get(f"/api/messages/{SESSION_ID}?plan_id={PLAN_ID}", headers=h).status_code == 200
    assert client.post(f"/api/recalculate_plan_status/{SESSION_ID}/{PLAN_ID}", headers=h).status_code == 200
    assert orchestrator.recalculated == [PLAN_ID]


def test_task_injector_closes_even_when_model_analysis_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = []

    class Injector:
        def __init__(self, **_kwargs):
            pass

        async def analyze_injection_request(self, **_kwargs):
            raise RuntimeError("sensitive diagnostic")

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(orch_router, "TaskInjector", Injector)
    response = client.post("/api/inject_task", json=_INJECT, headers=_headers(OWNER))
    assert response.status_code == 500
    assert closed == [True]
    assert "sensitive diagnostic" not in response.text


@pytest.mark.parametrize(
    "user_request,agent,tool,parameters",
    [
        ("Analyze latest 10-Q filing", "SEC_Agent", "sec_filings", "{}"),
        ("Get 5-year financial metrics", "Company_Agent", "get_financial_metrics", "{}"),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", "{}"),
        ("Analyze latest annual SEC report", "SEC_Agent", "sec_filings", '{"report_type":"10-Q"}'),
        ("Analyze the latest quarterly report", "Company_Agent", "get_company_profile", "{}"),
    ],
)
def test_injection_route_requests_clarification_before_writing_dropped_options(
    client: TestClient, orchestrator: _FakeOrchestrator, monkeypatch: pytest.MonkeyPatch,
    user_request: str, agent: str, tool: str, parameters: str,
) -> None:
    from app.services.task_injector import TaskInjector

    orchestrator.available_agents = {
        agent: {"tools": [tool], "description": "synthetic catalog"},
    }

    class Injector:
        def __init__(self, *, agent_capabilities):
            self.inner = TaskInjector.__new__(TaskInjector)
            self.inner.agent_capabilities = agent_capabilities

        async def analyze_injection_request(self, **_kwargs):
            response = (
                f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: {agent}\n"
                f"FUNCTION: {tool}\nPARAMETERS: {parameters}"
            )
            return self.inner._parse_analysis(response, [])

        def create_new_step(self, **kwargs):
            return self.inner.create_new_step(**kwargs)

        async def close(self):
            pass

    monkeypatch.setattr(orch_router, "TaskInjector", Injector)
    response = client.post(
        "/api/inject_task", json={**_INJECT, "task_request": user_request}, headers=_headers(OWNER)
    )
    assert response.status_code == 200
    assert response.json()["success"] is False
    assert response.json()["action"] == "clarification_needed"


def test_create_plan_logs_do_not_include_the_objective_or_user_identity(client: TestClient) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as events:
        response = client.post(
            "/api/input_task", json={"description": "private-unit-canary"}, headers=_headers(OWNER)
        )
    assert response.status_code == 200
    assert "private-unit-canary" not in str(events)
    assert OWNER not in str(events)


def test_owner_can_list_plans_for_session_200(
    client: TestClient, orchestrator: _FakeOrchestrator
) -> None:
    resp = client.get(f"/api/plans/{SESSION_ID}", headers=_headers(OWNER))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body) == 1
    assert body[0]["id"] == PLAN_ID
    assert body[0]["session_id"] == SESSION_ID
    assert body[0]["initial_goal"] == "analyze MSFT"
    assert body[0]["total_steps"] == 2
    assert body[0]["completed_steps"] == 1
    assert body[0]["ticker"] == "MSFT"


def test_owner_can_list_steps_200(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.get(f"/api/steps/{SESSION_ID}/{PLAN_ID}", headers=_headers(OWNER))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [s["id"] for s in body] == ["step-1", "step-2"]
    assert all(s["plan_id"] == PLAN_ID for s in body)
    assert orchestrator.cosmos.step_reads == 1


def test_owner_can_delete_own_session(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.delete(f"/api/sessions/{SESSION_ID}", headers=_headers(OWNER))
    assert resp.status_code == 200
    assert orchestrator.cosmos.deleted == [SESSION_ID]


def test_legacy_session_delete_reports_conflict(client, orchestrator, monkeypatch) -> None:
    from app.persistence.finagent_state_repository import LegacySessionReadOnlyError

    async def blocked(_session_id):
        raise LegacySessionReadOnlyError("Session contains read-only legacy data")

    monkeypatch.setattr(orchestrator.cosmos, "delete_session", blocked)
    response = client.delete(f"/api/sessions/{SESSION_ID}", headers=_headers(OWNER))
    assert response.status_code == 409
    assert "read-only legacy" in response.json()["detail"]
    assert orchestrator.cosmos.deleted == []


def test_easyauth_access_token_is_validated_for_cookie_authenticated_requests(client) -> None:
    token = _headers(OWNER)["Authorization"].removeprefix("Bearer ")
    response = client.get(
        f"/api/plans/{SESSION_ID}/{PLAN_ID}",
        headers={"X-MS-TOKEN-AAD-ACCESS-TOKEN": token},
    )
    assert response.status_code == 200
    assert response.json()["user_id"] == OWNER


@pytest.mark.parametrize("authorization", [None, "Bearer invalid"])
def test_platform_headers_never_bypass_bearer_validation(client, authorization) -> None:
    headers = {
        "X-MS-TOKEN-AAD-ACCESS-TOKEN": "not-a-signed-token",
        "X-MS-CLIENT-PRINCIPAL-ID": OWNER,
    }
    if authorization:
        headers["Authorization"] = authorization
        headers["X-MS-TOKEN-AAD-ACCESS-TOKEN"] = _headers(OWNER)["Authorization"].removeprefix("Bearer ")
    assert client.get(f"/api/plans/{SESSION_ID}/{PLAN_ID}", headers=headers).status_code == 401


def test_input_task_new_session_is_allowed(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.post(
        "/api/input_task",
        json={"description": "analyze MSFT", "session_id": "brand-new"},
        headers=_headers(OTHER),
    )
    assert resp.status_code == 200
    assert orchestrator.created[0].user_id == OTHER
