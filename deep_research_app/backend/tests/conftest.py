"""Shared fixtures for the Deep Research backend tests.

Everything here is a UNIT-TEST DOUBLE: a hermetic environment, a keyless token-credential stub and a local
``BaseChatClient`` whose "model" is a plain function. None of it is imported by runtime code, and a passing
test using these doubles is NOT evidence about model quality or provider connectivity (the live smoke in the
change record covers connectivity).
"""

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
    "ENVIRONMENT", "APIM_", "DEEP_RESEARCH_", "TAVILY_", "CORS_",
)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch):
    """Strip every setting the app reads so a developer shell / .env can never change a test outcome."""
    for name in list(os.environ):
        if name.upper().startswith(_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    from accelerator_common.settings import get_settings

    from app.auth import principal as principal_module

    get_settings.cache_clear()
    principal_module._auth_components.cache_clear()
    yield
    get_settings.cache_clear()
    principal_module._auth_components.cache_clear()


@pytest.fixture
def dev_auth(monkeypatch: pytest.MonkeyPatch):
    """The shared module's local-development sample user (no token needed) - a UNIT-TEST convenience only.

    The principal it yields is the shared ``sample_user()``; ownership tests use ``principal_user_id`` of it.
    """
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", "true")
    monkeypatch.setenv("OBS_ENVIRONMENT", "local")
    from app.auth import principal as principal_module

    principal_module._auth_components.cache_clear()
    from accelerator_common.identity.easy_auth import sample_user

    return sample_user()


class TokenCred:
    """Minimal Entra ``TokenCredential`` test double (never asked for a token in unit tests)."""

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:  # pragma: no cover
        return SimpleNamespace(token="unit-test-token", expires_on=0)


def _system_text(messages: Any) -> str:
    return " ".join((m.text or "") for m in messages if m.role in ("system", "developer")).lower()


def persona_of(messages: Any, options: Any) -> str:
    """The agent persona (instructions) the model call carries, however the client delivers them."""
    return (_system_text(messages) + " " + str((options or {}).get("instructions", ""))).lower()


def _user_text(messages: Any) -> str:
    return " ".join((m.text or "") for m in messages if m.role == "user")


_PLAN_REPLY = """RESEARCH AREAS:
1. Market structure: why the segment is organised the way it is
2. Recent developments: what changed in the last two years
3. Risks and constraints: what could limit the outcome

STRATEGY:
Triangulate the uploaded documents.

ESTIMATED DURATION:
6 minutes"""


def scripted_reply(messages: Any, options: Any) -> str:
    """Deterministic persona-based reply used ONLY by test doubles (never imported by runtime code)."""
    persona = persona_of(messages, options)
    if "research planner" in persona:
        return _PLAN_REPLY
    if "query generator" in persona:
        return '["double query one", "double query two"]'
    if "expert researcher" in persona:
        return "Finding grounded in the supplied context [1]."
    if "research synthesizer" in persona:
        return "# Report\n\nBody text [1].\n\n## Sources\n\n[1] Uploaded Document\n    file-1\n"
    if "research editor" in persona:
        return "# Report (edited)\n\nBody text [1].\n\n## Sources\n\n[1] Uploaded Document\n    file-1\n"
    if "executive summaries" in persona:
        return "Executive summary of the findings."
    return "draft output"


def make_fake_chat_client(reply=scripted_reply, *, stream_chunks: int = 3, repeat_final_text: bool = True):
    """A GA ``BaseChatClient`` whose model is a local function; records every call.

    Streaming mimics the Responses API the real provider speaks (verified against Caldova APIM): the text arrives
    as several ``append`` deltas and is then repeated COMPLETE in one final ``replace`` snapshot
    (``response.output_text.done``). Code that joins raw update text returns every reply twice; the framework's
    own merge returns it once. ``await asyncio.sleep(0)`` between chunks lets concurrent agents interleave the
    way real network streams do. ``repeat_final_text=False`` models a provider that streams deltas only.
    """
    import asyncio

    from agent_framework import BaseChatClient, ChatResponse, ChatResponseUpdate, Content, Message, ResponseStream

    class FakeChatClient(BaseChatClient):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[dict] = []

        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            text = reply(messages, options)
            self.calls.append({"stream": stream, "options": dict(options or {}), "messages": list(messages)})
            if stream:

                async def _updates():
                    size = max(1, -(-len(text) // max(1, stream_chunks)))
                    for start in range(0, max(len(text), 1), size):
                        await asyncio.sleep(0)
                        yield ChatResponseUpdate(
                            role="assistant",
                            message_id="fake-message",
                            contents=[Content.from_text(text=text[start : start + size], merge_mode="append")],
                        )
                    if repeat_final_text:
                        yield ChatResponseUpdate(
                            role="assistant",
                            message_id="fake-message",
                            contents=[Content.from_text(text=text, merge_mode="replace")],
                        )

                return ResponseStream(_updates(), finalizer=ChatResponse.from_updates)

            async def _respond():
                return ChatResponse(messages=[Message(role="assistant", contents=[text])], response_id="fake")

            return _respond()

    return FakeChatClient()


@pytest.fixture
def fake_client():
    return make_fake_chat_client()


def make_runtime(reply=scripted_reply, *, client=None):
    """A real ``ResearchRuntime`` over the real ``FoundryRuntimeFactory`` with a fake chat client injected."""
    from accelerator_common.foundry import FoundryRuntimeFactory

    from app.services.research_runtime import ResearchRuntime

    factory = FoundryRuntimeFactory(project_endpoint="https://project.invalid", credential=TokenCred())
    return ResearchRuntime(factory, client=client or make_fake_chat_client(reply))


@pytest.fixture
def runtime(fake_client):
    """The default runtime: scripted replies, with ``fake_client`` exposed so tests can inspect its calls."""
    return make_runtime(client=fake_client)


class LogRecorder:
    """Stands in for a module-level structlog ``logger`` and keeps every ``(level, event, fields)`` it receives."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def __getattr__(self, level: str):
        def _record(event: str = "", *args: Any, **fields: Any) -> None:
            self.records.append((level, event, fields))

        return _record

    def text(self) -> str:
        """Everything that was logged, flattened - for "this secret never reached a log line" assertions."""
        import json

        return json.dumps(self.records, default=str)


def record_logs(monkeypatch: pytest.MonkeyPatch, module: Any, attribute: str = "logger") -> LogRecorder:
    """Replace ``module.logger`` with a :class:`LogRecorder` for the rest of the test."""
    recorder = LogRecorder()
    monkeypatch.setattr(module, attribute, recorder)
    return recorder
