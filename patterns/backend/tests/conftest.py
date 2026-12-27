"""Shared fixtures for the patterns backend tests (hermetic env, import path, deterministic chat client)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_ENV_PREFIXES = (
    "IQ_", "FEATURE_", "ENABLE_", "OBS_", "ACCEL_", "ALLOW_", "MODEL_", "AUTH_", "OTEL_", "AZURE_", "COSMOS",
    "APPLICATIONINSIGHTS", "FOUNDRY_", "REQUIRE_", "COMPLIANCE_", "M365_", "PREVIEW_", "OBSERVABILITY_",
    "ENVIRONMENT", "APIM_", "PATTERNS_", "USER_ROLE", "PDF_PATH",
)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        if name.upper().startswith(_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    from accelerator_common.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TokenCred:
    """Minimal Entra ``TokenCredential`` test double (never asked for a token in unit tests)."""

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:  # pragma: no cover
        return SimpleNamespace(token="unit-test-token", expires_on=0)


def _system_text(messages: Any) -> str:
    return " ".join((m.text or "") for m in messages if m.role in ("system", "developer")).lower()


def scripted_reply(messages: Any, options: Any) -> str:
    """Deterministic role-based reply used ONLY by test doubles (never imported by runtime code)."""
    persona = (_system_text(messages) + " " + str((options or {}).get("instructions", ""))).lower()
    if "moderator" in persona:
        return "Reasoning ok. DECISION: CONCLUDE"
    if "reviewer" in persona:
        return "Looks good. VERDICT: APPROVED"
    if "risk assessment" in persona:
        return "risk analysis"
    if "pros and cons" in persona:
        return "pros and cons analysis"
    if "summariz" in persona:
        return "summary"
    return "draft output"


def make_fake_chat_client(reply=scripted_reply):
    """A GA ``BaseChatClient`` whose model is a local function; records every call."""
    from agent_framework import BaseChatClient, ChatResponse, ChatResponseUpdate, Message, ResponseStream

    class FakeChatClient(BaseChatClient):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[dict] = []

        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            text = reply(messages, options)
            self.calls.append({"stream": stream, "options": dict(options or {}), "messages": list(messages)})
            if stream:

                async def _updates():
                    yield ChatResponseUpdate(role="assistant", contents=[{"type": "text", "text": text}])

                return ResponseStream(_updates(), finalizer=ChatResponse.from_updates)

            async def _respond():
                return ChatResponse(messages=[Message(role="assistant", contents=[text])], response_id="fake")

            return _respond()

    return FakeChatClient()


@pytest.fixture
def fake_client():
    return make_fake_chat_client()


@pytest.fixture
def agent_factory(fake_client):
    from accelerator_common.foundry import FoundryRuntimeFactory
    from common.agents import AgentFactory

    runtime = FoundryRuntimeFactory(project_endpoint="https://project.invalid", credential=TokenCred())
    return AgentFactory(runtime=runtime, chat_client=fake_client)
