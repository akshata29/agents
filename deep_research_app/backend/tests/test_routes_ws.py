"""WebSocket route ``/ws/research/{execution_id}`` - UNIT-TEST DOUBLES (see ``app_harness``).

The handshake is authenticated by the shared bearer-token dependency BEFORE it is accepted; every message here
is produced by the real route over the in-memory doubles. Browser-side token delivery is a deployment concern
(tracked in the change record) and is not exercised here.
"""

# Pytest fixtures (env, task_env, account) are imported by name from the shared harness and re-declared as test
# parameters; that is the intended pytest idiom, so ruff's F811 is suppressed for this module.
# ruff: noqa: F811

from __future__ import annotations

import time
from typing import Any, Dict

import pytest
from app_harness import DEV_USER_ID, put_execution
from app_harness import env, task_env  # noqa: F401 - fixtures
from starlette.websockets import WebSocketDisconnect
from test_research_repository import STATE, account, run_doc  # noqa: F401

from app import main as main_module
from app.persistence import PersistenceUnavailableError

NOT_FOUND = "Execution not found in active executions or history"


def _until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _next_event(ws) -> Dict[str, Any]:
    """The next message that is not a periodic ``progress`` tick."""
    while True:
        message = ws.receive_json()
        if message["type"] != "progress":
            return message


def _closed(ws) -> bool:
    try:
        ws.receive_json()
    except WebSocketDisconnect:
        return True
    return False


# --------------------------------------------------------------------------- handshake authentication


def test_handshake_without_a_token_is_closed_before_accept(env):
    put_execution("exec-1")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with env.client.websocket_connect("/ws/research/exec-1"):
            pass
    assert excinfo.value.code == 1008
    assert main_module.websocket_connections == {}


def test_handshake_with_a_malformed_authorization_header_is_closed(env):
    put_execution("exec-1")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with env.client.websocket_connect("/ws/research/exec-1", headers={"Authorization": "Basic abc"}):
            pass
    assert excinfo.value.code == 1008


def test_handshake_does_not_trust_a_client_principal_header(env):
    put_execution("exec-1")
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with env.client.websocket_connect(
            "/ws/research/exec-1", headers={"x-ms-client-principal-id": DEV_USER_ID, "x-ms-client-principal-name": "u"}
        ):
            pass
    assert excinfo.value.code == 1008


# --------------------------------------------------------------------------- ownership


def test_a_foreign_or_missing_execution_is_reported_identically_and_closed(env, dev_auth):
    put_execution("exec-theirs", user="someone-else")
    env.account.seed(STATE, run_doc("run-theirs", user="someone-else"))
    for execution_id in ("exec-theirs", "run-theirs", "never-heard-of"):
        with env.client.websocket_connect(f"/ws/research/{execution_id}") as ws:
            assert ws.receive_json() == {"type": "error", "execution_id": execution_id, "error": NOT_FOUND}
            assert _closed(ws)
    assert main_module.websocket_connections == {}


def test_unreadable_history_is_reported_as_unavailable(env, dev_auth, monkeypatch):
    async def down(*args, **kwargs):
        raise PersistenceUnavailableError("down")

    monkeypatch.setattr(env.repository, "get_run", down)
    with env.client.websocket_connect("/ws/research/run-1") as ws:
        message = ws.receive_json()
        assert message["type"] == "error"
        assert message["error"] == "Research history is temporarily unavailable"
        assert _closed(ws)


# --------------------------------------------------------------------------- active executions


def test_a_finished_execution_streams_status_progress_and_completed_then_closes(env, dev_auth):
    put_execution(
        "exec-done", status="completed", progress=100.0,
        results={"final_report": "# Report", "raw_response": {"provider": "payload"}},
    )
    with env.client.websocket_connect("/ws/research/exec-done") as ws:
        first = ws.receive_json()
        assert first["type"] == "status" and first["message"] == "Connected to execution updates"
        progress = ws.receive_json()
        assert progress["type"] == "progress" and progress["message"] == "Progress: 100.0%"
        done = ws.receive_json()
        assert done["type"] == "completed" and done["status"] == "completed"
        # Provider payloads are never forwarded to the browser.
        assert done["result"] == {"final_report": "# Report"}
        assert _closed(ws)
    assert _until(lambda: main_module.websocket_connections == {})


def test_a_failed_execution_reports_its_error(env, dev_auth):
    put_execution("exec-failed", status="failed", error="The research workflow produced no report")
    with env.client.websocket_connect("/ws/research/exec-failed") as ws:
        done = _next_event(ws)  # the "Connected" status
        done = _next_event(ws)
        assert done["type"] == "completed" and done["status"] == "failed"
        assert done["error"] == "The research workflow produced no report"


def test_a_running_execution_streams_progress_until_it_finishes(env, dev_auth):
    record = put_execution("exec-run", status="running", progress=12.5, current_task="Phase 1")
    with env.client.websocket_connect("/ws/research/exec-run") as ws:
        assert ws.receive_json()["type"] == "status"
        progress = ws.receive_json()
        assert progress["type"] == "progress"
        assert progress["progress"] == 12.5 and progress["current_task"] == "Phase 1"
        assert progress["status"] == "running"
        record.update(status="completed", progress=100.0, results={"final_report": "# R"})
        done = _next_event(ws)
        assert done["type"] == "completed" and done["result"] == {"final_report": "# R"}


def test_a_run_removed_from_memory_ends_the_stream(env, dev_auth):
    put_execution("exec-gone", status="running")
    with env.client.websocket_connect("/ws/research/exec-gone") as ws:
        assert ws.receive_json()["type"] == "status"
        assert ws.receive_json()["type"] == "progress"
        main_module.active_executions.pop("exec-gone")
        assert _closed(ws)


def test_broadcasts_reach_only_the_sockets_of_that_execution(env, dev_auth):
    put_execution("exec-a", status="running")
    put_execution("exec-b", status="running")
    with env.client.websocket_connect("/ws/research/exec-a") as a, env.client.websocket_connect("/ws/research/exec-b") as b:
        for ws in (a, b):
            assert ws.receive_json()["type"] == "status"
            assert ws.receive_json()["type"] == "progress"
        assert _until(lambda: len(main_module.websocket_connections) == 2)

        env.call(
            main_module.broadcast_to_execution, "exec-a",
            {"type": "complete", "execution_id": "exec-a", "status": "completed", "results": {"raw_response": "x"}},
        )
        got_a = _next_event(a)
        assert got_a["execution_id"] == "exec-a" and got_a["type"] == "complete"
        assert "raw_response" not in got_a["results"]

        env.call(
            main_module.broadcast_to_execution, "exec-b",
            {"type": "error", "execution_id": "exec-b", "status": "failed", "error": "boom"},
        )
        # B's next event is its own error: A's completion was never delivered to it.
        got_b = _next_event(b)
        assert got_b["execution_id"] == "exec-b" and got_b["type"] == "error"
    assert _until(lambda: main_module.websocket_connections == {})


def test_a_broadcast_to_a_closed_socket_does_not_fail_the_run(env, dev_auth):
    class Dead:
        async def send_json(self, payload):
            raise RuntimeError("socket closed by peer")

    main_module.websocket_connections["exec-x"] = [Dead()]
    env.call(main_module.broadcast_to_execution, "exec-x", {"type": "progress"})
    assert "exec-x" not in main_module.websocket_connections


# --------------------------------------------------------------------------- persisted executions


def test_a_persisted_execution_is_replayed_once(env, dev_auth):
    env.account.seed(
        STATE,
        run_doc(
            "run-h", user=DEV_USER_ID, topic="Topic", status="completed", research_report="# H", summary="S",
            execution_details={
                "tasks": [
                    {"task_number": 1, "name": "planner", "status": "completed", "agent": "planner",
                     "output": "plan", "duration": 1.5}
                ]
            },
        ),
    )
    with env.client.websocket_connect("/ws/research/run-h") as ws:
        assert ws.receive_json() == {
            "type": "status", "execution_id": "run-h", "status": "completed", "message": "Loaded historical execution",
        }
        task = ws.receive_json()
        assert task["type"] == "task_update"
        assert (task["task_id"], task["task_name"], task["agent"], task["duration"]) == (1, "planner", "planner", 1.5)
        done = ws.receive_json()
        assert done["type"] == "completed" and done["status"] == "completed"
        assert done["result"]["final_report"] == "# H" and done["result"]["executive_summary"] == "S"
        assert done["error"] is None
    # The client closing the socket is the only way the replay ends; nothing is left subscribed.
    assert main_module.websocket_connections == {}


def test_a_persisted_failed_run_is_replayed_with_its_error(env, dev_auth):
    env.account.seed(
        STATE, run_doc("run-f", user=DEV_USER_ID, status="failed", error_message="The research workflow produced no report")
    )
    with env.client.websocket_connect("/ws/research/run-f") as ws:
        assert ws.receive_json()["status"] == "failed"
        done = ws.receive_json()
        assert done["type"] == "completed" and done["status"] == "failed"
        assert done["error"] == "The research workflow produced no report"
        assert done["result"] is None
