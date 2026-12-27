"""FastAPI surface: Entra-only identity, per-user isolation, no simulated fallbacks."""

from __future__ import annotations

import importlib
import sys
import time

import pytest
from fastapi.testclient import TestClient

from accelerator_common.identity import Principal


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", "true")
    sys.modules.pop("api", None)
    module = importlib.import_module("api")
    monkeypatch.setattr(module, "init_observability", lambda app=None: None)
    module.executions.clear()
    module.execution_owners.clear()
    module._auth_components.cache_clear()
    return module


def _principal(oid: str) -> Principal:
    return Principal(oid=oid, tid="t", appid="a", upn=f"{oid}@example.invalid")


def _wait(client, path, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(path).json()
        if body["status"] in ("completed", "failed", "cancelled"):
            return body
        time.sleep(0.05)
    raise AssertionError("execution did not finish")


def test_health_and_pattern_catalog_are_public(api):
    with TestClient(api.app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        names = {p["name"] for p in client.get("/patterns").json()}
        assert {"Sequential", "Concurrent", "Group Chat", "Handoff", "Magentic", "Deep Research"} == names
        assert client.get("/patterns/sequential").status_code == 200
        assert client.get("/patterns/nope").status_code == 404


def test_system_status_reports_gateway_configuration_without_secrets(api, monkeypatch):
    monkeypatch.setenv("APIM_GATEWAY_URL", "https://apim.example.invalid")
    monkeypatch.setenv("APIM_AUDIENCE_SCOPE", "x/.default")
    api.get_settings.cache_clear()
    with TestClient(api.app) as client:
        body = client.get("/system/status").json()
    assert body == {
        "azure_openai_configured": True,
        "agent_framework_available": True,
        "endpoint": "https://apim.example.invalid",
        "model": "gpt-5.4-mini",
    }


def test_forged_easyauth_headers_do_not_authenticate(api, monkeypatch):
    monkeypatch.delenv("ENVIRONMENT")
    monkeypatch.delenv("ALLOW_DEV_SAMPLE_USER")
    api._auth_components.cache_clear()
    with TestClient(api.app) as client:
        forged = {"x-ms-client-principal-id": "attacker", "x-ms-client-principal-name": "evil"}
        response = client.post("/patterns/execute", json={"pattern": "sequential", "task": "t"}, headers=forged)
        assert response.status_code == 401
        assert client.get("/patterns/history", headers=forged).status_code == 401


def test_unknown_pattern_is_400(api):
    with TestClient(api.app) as client:
        assert client.post("/patterns/execute", json={"pattern": "nope", "task": "t"}).status_code == 400


def test_execution_runs_real_runner_and_streams_agent_activity(api, monkeypatch):
    async def runner(task, agent_callback=None):
        agent_callback("Planner", task, "plan")
        return [
            {"agent": "Planner", "input": task, "output": "plan", "timestamp": "t1"},
            {"agent": "Writer", "input": "Output from Planner", "output": "draft", "timestamp": "t2"},
        ]

    monkeypatch.setitem(api.PATTERN_FUNCTIONS, "sequential", runner)
    with TestClient(api.app) as client:
        started = client.post("/patterns/execute", json={"pattern": "sequential", "task": "do it"}).json()
        body = _wait(client, f"/patterns/status/{started['execution_id']}")
    assert body["status"] == "completed" and body["progress"] == 1.0
    assert [(a["agent"], a["output"]) for a in body["agent_outputs"]] == [("Planner", "plan"), ("Writer", "draft")]


def test_failed_pattern_is_reported_failed_with_no_simulated_output(api, monkeypatch):
    async def runner(task, agent_callback=None):
        raise RuntimeError("gateway returned 429")

    monkeypatch.setitem(api.PATTERN_FUNCTIONS, "concurrent", runner)
    with TestClient(api.app) as client:
        started = client.post("/patterns/execute", json={"pattern": "concurrent", "task": "x"}).json()
        body = _wait(client, f"/patterns/status/{started['execution_id']}")
    assert body["status"] == "failed"
    assert "RuntimeError: gateway returned 429" in body["error"]
    assert body["agent_outputs"] == []  # the legacy canned fallback is gone
    assert not hasattr(api, "generate_realistic_agent_output")
    assert not hasattr(api, "execute_pattern_with_live_simulation")


def test_deep_research_mode_is_forwarded(api, monkeypatch):
    seen = {}

    async def runner(task, mode=None, agent_callback=None, **kw):
        seen["mode"] = mode
        return []

    monkeypatch.setitem(api.PATTERN_FUNCTIONS, "deep_research", runner)
    with TestClient(api.app) as client:
        started = client.post("/patterns/execute", json={"pattern": "deep_research", "task": "x", "mode": "reviewer"}).json()
        _wait(client, f"/patterns/status/{started['execution_id']}")
    assert seen["mode"] == "reviewer"


def test_executions_are_isolated_per_authenticated_user(api, monkeypatch):
    async def runner(task, agent_callback=None):
        return []

    monkeypatch.setitem(api.PATTERN_FUNCTIONS, "sequential", runner)
    with TestClient(api.app) as client:
        api.app.dependency_overrides[api.current_principal] = lambda: _principal("alice")
        started = client.post("/patterns/execute", json={"pattern": "sequential", "task": "mine"}).json()
        eid = started["execution_id"]
        _wait(client, f"/patterns/status/{eid}")
        assert [e["execution_id"] for e in client.get("/patterns/history").json()] == [eid]

        api.app.dependency_overrides[api.current_principal] = lambda: _principal("bob")
        assert client.get(f"/patterns/status/{eid}").status_code == 404
        assert client.post(f"/patterns/cancel/{eid}").status_code == 404
        assert client.get("/patterns/history").json() == []
        api.app.dependency_overrides.clear()


def test_cosmos_history_requires_persistence_and_never_accepts_a_user_id(api):
    with TestClient(api.app) as client:
        assert client.get("/patterns/history/cosmos").status_code == 503
        # a caller-supplied user_id query parameter is ignored (no IDOR): still 503, not another user's data
        assert client.get("/patterns/history/cosmos?user_id=someone-else").status_code == 503


def test_api_prefixed_aliases_exist(api):
    with TestClient(api.app) as client:
        assert client.get("/api/patterns").status_code == 200
        assert client.get("/api/system/status").status_code == 200
