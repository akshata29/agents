"""C-04 / H-01 / H-02: advisor auth guard, PII agent leak removal, recording notice, WS hijack.

The advisor and finagent backends both use a top-level ``app`` package, so modules are
loaded under a temporary ``app`` alias (restored after each test) to avoid cross-app collisions.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

APP_DIR = Path(__file__).resolve().parents[1] / "app"

SSN = "000-12-3456"
EMAIL = "canary.user@example.test"
TEXT = f"My SSN is {SSN} and email is {EMAIL}. Please rebalance my IRA."

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture()
def advisor_app() -> Iterator[None]:
    """Alias ``app`` to the advisor package for the duration of one test."""
    saved = {k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")}
    for key in saved:
        del sys.modules[key]
    pkg = types.ModuleType("app")
    pkg.__path__ = [str(APP_DIR)]  # type: ignore[attr-defined]
    sys.modules["app"] = pkg
    try:
        yield
    finally:
        for key in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
            del sys.modules[key]
        sys.modules.update(saved)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ENVIRONMENT", "ALLOW_DEV_SAMPLE_USER"):
        monkeypatch.delenv(name, raising=False)


def _hdr(user: str) -> Dict[str, str]:
    return {"x-ms-client-principal-id": user}


# --------------------------------------------------------------------------- auth guard


def test_resolve_user_id_fails_closed(advisor_app: None) -> None:
    from app.auth.auth_guard import resolve_user_id

    assert resolve_user_id({}) is None
    assert resolve_user_id({"x-ms-client-principal-id": "   "}) is None
    assert resolve_user_id(_hdr("u1")) == "u1"


@pytest.mark.parametrize(
    "environment,allow",
    [("production", "true"), ("", "true"), ("local", ""), ("local", "false"), ("staging", "true")],
)
def test_dev_sample_requires_both_flags(
    advisor_app: None, monkeypatch: pytest.MonkeyPatch, environment: str, allow: str
) -> None:
    from app.auth.auth_guard import resolve_user_id

    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", allow)
    assert resolve_user_id({}) is None


@pytest.mark.parametrize("environment", ["local", "development", "test"])
def test_dev_sample_allowed_with_both_flags(
    advisor_app: None, monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    from app.auth.auth_guard import resolve_user_id

    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", "true")
    assert resolve_user_id({}) == "local-dev-user"


def test_require_user_http_401_and_ws_1008(advisor_app: None) -> None:
    from app.auth.auth_guard import require_user

    app = FastAPI()

    @app.get("/x", dependencies=[Depends(require_user)])
    async def _x() -> Dict[str, bool]:
        return {"ok": True}

    @app.websocket("/ws")
    async def _ws(websocket: WebSocket, user_id: str = Depends(require_user)) -> None:
        await websocket.accept()
        await websocket.send_json({"user": user_id})
        await websocket.close()

    client = TestClient(app)
    assert client.get("/x").status_code == 401
    assert client.get("/x", headers=_hdr("u1")).status_code == 200

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws"):
            pass
    assert exc.value.code == 1008
    with client.websocket_connect("/ws", headers=_hdr("u1")) as ws:
        assert ws.receive_json() == {"user": "u1"}


def test_advisor_routers_are_wired_with_auth_dependency(
    advisor_app: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Some routers construct agents (and Settings) at import time; supply inert placeholders.
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "placeholder-not-a-credential")
    from app.auth.auth_guard import require_user

    for module_name in (
        "app.api.history",
        "app.api.entity_pii",
        "app.api.orchestration",
        "app.api.summary",
        "app.routers.transcription",
        "app.routers.sentiment",
        "app.routers.recommendations",
    ):
        module = importlib.import_module(module_name)
        deps = [d.dependency for d in module.router.dependencies]
        assert require_user in deps, f"{module_name} router lacks require_user"


def test_rest_router_rejects_unauthenticated(advisor_app: None) -> None:
    from app.api import history

    app = FastAPI()
    app.include_router(history.router)
    resp = TestClient(app).get("/history/sessions")
    assert resp.status_code == 401


# --------------------------------------------------------------------------- PII agent


def _make_pii_agent():
    from app.agents.entity_pii_agent import EntityPIIAgent

    settings = SimpleNamespace(
        AZURE_OPENAI_API_KEY="k",
        AZURE_OPENAI_API_VERSION="2024-10-21",
        AZURE_OPENAI_ENDPOINT="https://example.invalid",
        AZURE_OPENAI_DEPLOYMENT="d",
    )
    agent = EntityPIIAgent(settings)

    class _FailingCompletions:
        async def create(self, **_: Any) -> Any:
            raise RuntimeError("offline")

    agent.client = SimpleNamespace(chat=SimpleNamespace(completions=_FailingCompletions()))
    return agent


def _assert_clean(payload: Any) -> None:
    blob = json.dumps(payload, default=str)
    assert SSN not in blob
    assert EMAIL not in blob
    assert "original_text" not in blob
    assert "redaction_map" not in blob


def test_redact_pii_returns_no_original_text_or_map(advisor_app: None) -> None:
    agent = _make_pii_agent()
    result = asyncio.run(agent.redact_pii(TEXT))
    assert SSN not in result["redacted_text"]
    assert result["redactions_made"] >= 1
    assert set(result) >= {"redacted_text", "redactions_made", "redactions_by_type"}
    _assert_clean(result)


def test_redact_pii_without_pii_has_no_original_text(advisor_app: None) -> None:
    agent = _make_pii_agent()
    result = asyncio.run(agent.redact_pii("Nothing sensitive here."))
    assert result["redactions_made"] == 0
    assert "original_text" not in result and "redaction_map" not in result


def test_detect_pii_returns_counts_not_values(advisor_app: None) -> None:
    agent = _make_pii_agent()
    result = asyncio.run(agent.detect_pii(TEXT))
    assert result["pii_found"] is True
    assert all(isinstance(v, int) for v in result["pii_by_type"].values())
    _assert_clean(result)


def test_extract_all_payload_has_no_raw_pii(advisor_app: None, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _make_pii_agent()

    async def _no_entities(_: str) -> Dict[str, List[Any]]:
        return {}

    monkeypatch.setattr(agent, "extract_entities", _no_entities)
    result = asyncio.run(agent.extract_all(TEXT, redact_pii=True))
    assert SSN not in (result["redacted_text"] or "")
    _assert_clean(result)


# --------------------------------------------------------------------------- recording notice + WS hijack


@pytest.fixture()
def transcription_module(advisor_app: None):
    return importlib.import_module("app.routers.transcription")


@pytest.fixture()
def ws_client(transcription_module):
    from app.infra.settings import get_settings

    app = FastAPI()
    app.include_router(transcription_module.router)
    app.dependency_overrides[get_settings] = lambda: SimpleNamespace()
    return TestClient(app)


def test_ws_unauthenticated_is_closed_1008(ws_client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect) as exc:
        with ws_client.websocket_connect("/transcription/ws/s1?recording_notice_acknowledged=true"):
            pass
    assert exc.value.code == 1008


def test_ws_requires_recording_notice(
    ws_client: TestClient, transcription_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: List[Any] = []

    async def _connect(*args: Any, **kwargs: Any) -> None:
        called.append(args)

    monkeypatch.setattr(transcription_module.ws_manager, "connect", _connect)
    with pytest.raises(WebSocketDisconnect) as exc:
        with ws_client.websocket_connect("/transcription/ws/s1", headers=_hdr("u1")):
            pass
    assert exc.value.code == 1008
    assert called == []
    assert "s1" not in transcription_module.ws_manager.session_owners


def test_ws_cannot_hijack_other_users_session(ws_client: TestClient, transcription_module) -> None:
    mgr = transcription_module.ws_manager
    victim_socket = object()
    mgr.session_owners["s-victim"] = "alice"
    mgr.active_connections["s-victim"] = victim_socket  # type: ignore[assignment]
    try:
        with pytest.raises(WebSocketDisconnect) as exc:
            with ws_client.websocket_connect(
                "/transcription/ws/s-victim?recording_notice_acknowledged=true", headers=_hdr("mallory")
            ):
                pass
        assert exc.value.code == 1008
        assert mgr.session_owners["s-victim"] == "alice"
        assert mgr.active_connections["s-victim"] is victim_socket
    finally:
        mgr.session_owners.pop("s-victim", None)
        mgr.active_connections.pop("s-victim", None)


def test_ws_owner_session_starts_with_notice(
    ws_client: TestClient, transcription_module, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: Dict[str, Any] = {}

    async def _connect(websocket: WebSocket, session_id: str, settings: Any, recording_notice_acknowledged: bool = False) -> None:
        seen["ack"] = recording_notice_acknowledged
        await websocket.accept()

    monkeypatch.setattr(transcription_module.ws_manager, "connect", _connect)
    with ws_client.websocket_connect(
        "/transcription/ws/s2?recording_notice_acknowledged=true", headers=_hdr("alice")
    ) as ws:
        ws.send_text(json.dumps({"type": "stop"}))
    assert seen["ack"] is True
    assert "s2" not in transcription_module.ws_manager.session_owners  # released on disconnect


def test_rest_transcript_endpoints_enforce_owner(ws_client: TestClient, transcription_module) -> None:
    mgr = transcription_module.ws_manager
    mgr.session_owners["s3"] = "alice"
    try:
        assert ws_client.get("/transcription/session/s3/transcript", headers=_hdr("mallory")).status_code == 403
        assert ws_client.post("/transcription/session/s3/stop", headers=_hdr("mallory")).status_code == 403
        assert ws_client.get("/transcription/session/s3/transcript", headers=_hdr("alice")).status_code == 200
        assert ws_client.get("/transcription/session/s3/transcript").status_code == 401
    finally:
        mgr.session_owners.pop("s3", None)


def test_transcript_text_never_logged_or_printed(transcription_module, capsys: pytest.CaptureFixture[str]) -> None:
    source = (APP_DIR / "routers" / "transcription.py").read_text(encoding="utf-8")
    assert "print(" not in source
    assert "text=evt.result.text" not in source
    assert 'text=segment["text"]' not in source
    assert "text=segment.get(\"text\")" not in source
