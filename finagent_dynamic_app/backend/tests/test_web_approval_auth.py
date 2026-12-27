"""C-03: legacy web approval / cancel / chat-confirm authentication and ownership guards."""

from __future__ import annotations

from datetime import datetime
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.auth.ownership import get_authenticated_user_details
from app.models.task_models import ActionResponse, AgentType, PlanStatus, PlanWithSteps, Step
from app.routers import chat as chat_router
from app.routers import orchestration as orch_router
from auth_test_utils import AUDIENCE, TENANT_ID, bearer_headers, configure_test_auth
from durable_test_utils import LeaseDouble

OWNER = "user-owner"
OTHER = "user-other"
PLAN_ID = "plan-1"
SESSION_ID = "sess-1"
STEP_ID = "step-1"


def _headers(user: str) -> Dict[str, str]:
    return bearer_headers(user)


class _FakeCosmos:
    def __init__(self) -> None:
        self.plan = SimpleNamespace(
            id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER, overall_status="in_progress", total_steps=1
        )
        self.step = SimpleNamespace(
            id=STEP_ID, plan_id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER, action="a", human_feedback=None
        )
        self.updated_plans: List[Any] = []

    async def get_plan(self, plan_id: str, session_id: str | None = None):
        return self.plan if plan_id == PLAN_ID else None

    async def get_step(self, step_id: str, session_id: str):
        return self.step if step_id == STEP_ID else None

    async def get_steps_by_plan(self, plan_id: str, session_id: str):
        return [
            Step(
                id=STEP_ID, plan_id=plan_id, session_id=session_id, user_id=OWNER,
                action="a", agent=list(AgentType)[0],
            )
        ]

    async def update_plan(self, plan: Any) -> None:
        self.updated_plans.append(plan)

    async def update_step(self, step: Any) -> None:
        return None


class _FakeOrchestrator:
    def __init__(self) -> None:
        self.cosmos = _FakeCosmos()
        self.approvals: List[Any] = []

    async def handle_step_approval(self, feedback: Any, *, actor: Any, assertion: Any = None) -> ActionResponse:
        self.approvals.append(feedback)
        return ActionResponse(
            step_id=feedback.step_id,
            plan_id=feedback.plan_id,
            session_id=feedback.session_id,
            success=True,
            result="ok",
        )

    async def get_plan_with_steps(self, plan_id: str, session_id: str):
        step = Step(
            id=STEP_ID, plan_id=plan_id, session_id=session_id, user_id=OWNER,
            action="a", agent=list(AgentType)[0],
        )
        return PlanWithSteps(
            id=plan_id, session_id=session_id, user_id=OWNER, initial_goal="g", summary=None,
            overall_status=PlanStatus.IN_PROGRESS, human_clarification_request=None,
            human_clarification_response=None, total_steps=1, completed_steps=0, failed_steps=0,
            timestamp=datetime.utcnow(), steps=[step], plan_approved=True,
        )

    @asynccontextmanager
    async def lock_plan(self, _plan_id):
        yield LeaseDouble()


@pytest.fixture()
def orchestrator() -> _FakeOrchestrator:
    return _FakeOrchestrator()


@pytest.fixture()
def client(orchestrator: _FakeOrchestrator, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("ALLOW_DEV_SAMPLE_USER", raising=False)
    configure_test_auth(monkeypatch)
    app = FastAPI()
    app.include_router(orch_router.router)
    app.include_router(chat_router.router)
    app.dependency_overrides[orch_router.get_task_orchestrator] = lambda: orchestrator
    return TestClient(app)


def _feedback(approved: bool = True) -> Dict[str, Any]:
    return {"step_id": STEP_ID, "plan_id": PLAN_ID, "session_id": SESSION_ID, "approved": approved}


# --------------------------------------------------------------------------- shared identity adapter


def test_auth_fails_closed_without_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("ALLOW_DEV_SAMPLE_USER", raising=False)
    with pytest.raises(HTTPException) as exc:
        get_authenticated_user_details({})
    assert exc.value.status_code == 401


@pytest.mark.parametrize(
    "environment,allow",
    [
        ("production", "true"),
        ("", "true"),
        ("local", ""),
        ("local", "false"),
        ("local", "true"),
        ("development", "1"),
    ],
)
def test_sample_user_requires_both_dev_env_and_opt_in(
    monkeypatch: pytest.MonkeyPatch, environment: str, allow: str
) -> None:
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", allow)
    with pytest.raises(HTTPException) as exc:
        get_authenticated_user_details({})
    assert exc.value.status_code == 401


@pytest.mark.parametrize("environment", ["development", "DEVELOPMENT"])
def test_sample_user_allowed_only_with_explicit_dev_opt_in(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", "true")
    details = get_authenticated_user_details({})
    assert details["user_principal_id"] == "00000000-0000-0000-0000-000000000001"


def test_valid_bearer_principal_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    configure_test_auth(monkeypatch)
    details = get_authenticated_user_details(_headers(OWNER))
    assert details["user_principal_id"] == OWNER


def test_auth_reads_backend_dotenv_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.infra import settings

    configure_test_auth(monkeypatch)
    for name in ("AZURE_TENANT_ID", "AUTH_AUDIENCES", "AZURE_AUTH_CLIENT_ID", "AUTH_ALLOWED_APP_IDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        settings,
        "dotenv_values",
        lambda *_args, **_kwargs: {"AZURE_TENANT_ID": TENANT_ID, "AUTH_AUDIENCES": AUDIENCE},
    )

    assert get_authenticated_user_details(_headers(OWNER))["user_principal_id"] == OWNER


def test_auth_process_environment_overrides_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.infra import settings

    configure_test_auth(monkeypatch)
    monkeypatch.setattr(
        settings,
        "dotenv_values",
        lambda *_args, **_kwargs: {"AZURE_TENANT_ID": "wrong-tenant", "AUTH_AUDIENCES": "wrong-audience"},
    )

    assert get_authenticated_user_details(_headers(OWNER))["user_principal_id"] == OWNER


@pytest.mark.parametrize("token_options", [{"app_only": True}, {"delegated": False}])
def test_web_routes_reject_app_only_and_non_delegated_tokens(
    client: TestClient, token_options: dict[str, bool]
) -> None:
    response = client.get("/api/auth/me", headers=bearer_headers(OWNER, **token_options))
    assert response.status_code == 401


def test_current_user_endpoint_never_returns_the_bearer_token(client: TestClient) -> None:
    response = client.get("/api/auth/me", headers=_headers(OWNER))
    assert response.status_code == 200
    assert response.json() == {
        "display_name": f"{OWNER}@example.test",
        "identity_assurance": "entra_jwt_validated",
    }


def test_spoofed_easyauth_headers_are_not_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    configure_test_auth(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        get_authenticated_user_details({"x-ms-client-principal-id": OWNER})
    assert exc.value.status_code == 401


def test_blank_principal_header_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    configure_test_auth(monkeypatch)
    with pytest.raises(HTTPException):
        get_authenticated_user_details({"x-ms-client-principal-id": "  "})


# --------------------------------------------------------------------------- orchestration


def test_approve_step_unauthenticated_is_401(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.post("/api/approve_step", json=_feedback())
    assert resp.status_code == 401
    assert orchestrator.approvals == []


def test_approve_step_non_owner_is_403_and_does_not_execute(
    client: TestClient, orchestrator: _FakeOrchestrator
) -> None:
    resp = client.post("/api/approve_step", json=_feedback(), headers=_headers(OTHER))
    assert resp.status_code == 403
    assert orchestrator.approvals == []


def test_reject_step_non_owner_is_403(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.post("/api/approve_step", json=_feedback(approved=False), headers=_headers(OTHER))
    assert resp.status_code == 403
    assert orchestrator.approvals == []


def test_approve_step_owner_succeeds(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.post("/api/approve_step", json=_feedback(), headers=_headers(OWNER))
    assert resp.status_code == 200
    assert len(orchestrator.approvals) == 1


def test_approve_step_requires_step_id(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    body = _feedback()
    body.pop("step_id")
    resp = client.post("/api/approve_step", json=body, headers=_headers(OWNER))
    assert resp.status_code == 400
    assert orchestrator.approvals == []


def test_approve_steps_batch_with_foreign_step_executes_nothing(
    client: TestClient, orchestrator: _FakeOrchestrator
) -> None:
    resp = client.post("/api/approve_steps", json=[_feedback()], headers=_headers(OTHER))
    assert resp.status_code == 403
    assert orchestrator.approvals == []


def test_approve_steps_unauthenticated_is_401(client: TestClient) -> None:
    assert client.post("/api/approve_steps", json=[_feedback()]).status_code == 401


def test_approve_steps_owner_succeeds(client: TestClient, orchestrator: _FakeOrchestrator) -> None:
    resp = client.post("/api/approve_steps", json=[_feedback()], headers=_headers(OWNER))
    assert resp.status_code == 200
    assert len(orchestrator.approvals) == 1


def test_bulk_approval_returns_a_valid_sanitized_failure(
    client: TestClient, orchestrator: _FakeOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(_feedback: Any, *, actor: Any, assertion: Any = None) -> ActionResponse:
        raise RuntimeError("sensitive diagnostic")

    monkeypatch.setattr(orchestrator, "handle_step_approval", fail)
    response = client.post("/api/approve_steps", json=[_feedback()], headers=_headers(OWNER))
    assert response.status_code == 200
    result = response.json()[0]
    assert result["step_id"] == STEP_ID
    assert result["plan_id"] == PLAN_ID
    assert result["session_id"] == SESSION_ID
    assert result["success"] is False
    assert "sensitive diagnostic" not in response.text


# --------------------------------------------------------------------------- chat


@pytest.fixture()
def chat_enabled(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    monkeypatch.setattr(chat_router.Settings, "enable_chat_autorun", True, raising=False)
    started: List[Dict[str, Any]] = []

    class _Manager:
        def is_running(self, _task_id: str) -> bool:
            return False

        async def start_run(self, **kwargs: Any) -> None:
            started.append(kwargs)

        async def cancel_run(self, **_: Any) -> bool:
            return False

    monkeypatch.setattr(chat_router, "_chat_run_manager", _Manager())
    monkeypatch.setattr(chat_router, "_get_chat_publisher", lambda settings: SimpleNamespace(is_enabled=False))
    monkeypatch.setattr(chat_router, "Settings", lambda: SimpleNamespace(enable_chat_autorun=True))
    return started


def test_chat_confirm_unauthenticated_is_401(client: TestClient, chat_enabled: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/chat/confirm", json={"task_id": PLAN_ID, "session_id": SESSION_ID})
    assert resp.status_code == 401
    assert chat_enabled == []


def test_chat_confirm_non_owner_is_403(client: TestClient, chat_enabled: List[Dict[str, Any]]) -> None:
    resp = client.post(
        "/api/chat/confirm",
        json={"task_id": PLAN_ID, "session_id": SESSION_ID, "approve_all_steps": True},
        headers=_headers(OTHER),
    )
    assert resp.status_code == 403
    assert chat_enabled == []


def test_chat_confirm_without_explicit_approval_is_rejected(
    client: TestClient, chat_enabled: List[Dict[str, Any]]
) -> None:
    resp = client.post(
        "/api/chat/confirm",
        json={"task_id": PLAN_ID, "session_id": SESSION_ID, "action": "continue"},
        headers=_headers(OWNER),
    )
    assert resp.status_code == 400
    assert chat_enabled == []


def test_chat_confirm_unknown_approved_step_is_rejected(
    client: TestClient, chat_enabled: List[Dict[str, Any]]
) -> None:
    resp = client.post(
        "/api/chat/confirm",
        json={
            "task_id": PLAN_ID, "session_id": SESSION_ID, "approved_step_ids": ["nope"],
            "plan_approval_hash": _reviewed_plan_hash(),
        },
        headers=_headers(OWNER),
    )
    assert resp.status_code == 404
    assert chat_enabled == []


def test_chat_confirm_explicit_approval_starts_run_for_approved_steps_only(
    client: TestClient, chat_enabled: List[Dict[str, Any]]
) -> None:
    resp = client.post(
        "/api/chat/confirm",
        json={
            "task_id": PLAN_ID,
            "session_id": SESSION_ID,
            "approved_step_ids": [STEP_ID],
            "approval_hashes": {STEP_ID: _reviewed_step_hash()},
            "plan_approval_hash": _reviewed_plan_hash(),
        },
        headers=_headers(OWNER),
    )
    assert resp.status_code == 200
    assert len(chat_enabled) == 1
    assert chat_enabled[0]["approved_step_ids"] == {STEP_ID}
    assert chat_enabled[0]["approved_step_hashes"] == {STEP_ID: _reviewed_step_hash()}
    assert chat_enabled[0]["user_id"] == OWNER


def _reviewed_step_hash() -> str:
    return Step(
        id=STEP_ID, plan_id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER,
        action="a", agent=list(AgentType)[0],
    ).approval_hash


def _reviewed_plan_hash() -> str:
    step = Step(
        id=STEP_ID, plan_id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER,
        action="a", agent=list(AgentType)[0],
    )
    return PlanWithSteps(
        id=PLAN_ID, session_id=SESSION_ID, user_id=OWNER, initial_goal="g", summary=None,
        overall_status=PlanStatus.IN_PROGRESS, human_clarification_request=None,
        human_clarification_response=None, total_steps=1, completed_steps=0, failed_steps=0,
        timestamp=datetime.utcnow(), steps=[step],
    ).plan_approval_hash


def test_chat_confirm_rejects_stale_approval_and_unsaved_edits(
    client: TestClient, chat_enabled: List[Dict[str, Any]]
) -> None:
    base = {
        "task_id": PLAN_ID, "session_id": SESSION_ID, "approved_step_ids": [STEP_ID],
        "plan_approval_hash": _reviewed_plan_hash(),
    }
    stale = client.post(
        "/api/chat/confirm", json={**base, "approval_hashes": {STEP_ID: "0" * 64}}, headers=_headers(OWNER)
    )
    assert stale.status_code == 409
    edits = client.post(
        "/api/chat/confirm",
        json={**base, "approval_hashes": {STEP_ID: _reviewed_step_hash()}, "steps": [{"id": STEP_ID, "action": "changed"}]},
        headers=_headers(OWNER),
    )
    assert edits.status_code == 400
    assert chat_enabled == []


def test_chat_cancel_requires_auth_and_ownership(
    client: TestClient, orchestrator: _FakeOrchestrator, chat_enabled: List[Dict[str, Any]]
) -> None:
    body = {"task_id": PLAN_ID, "session_id": SESSION_ID}
    assert client.post("/api/chat/cancel", json=body).status_code == 401
    assert client.post("/api/chat/cancel", json=body, headers=_headers(OTHER)).status_code == 403
    assert orchestrator.cosmos.updated_plans == []
    assert client.post("/api/chat/cancel", json=body, headers=_headers(OWNER)).status_code == 200
    assert len(orchestrator.cosmos.updated_plans) == 1
