"""Shared fixtures for the Advisor Productivity backend tests.

Everything in this module is a UNIT-TEST DOUBLE: a hermetic environment, a keyless token-credential stub, a local
``BaseChatClient`` whose "model" is a plain function, an in-memory Cosmos client and a fake Azure AI Language client.
None of it is imported by runtime code, and a passing test that uses these doubles is NOT evidence about managed
service behaviour, model quality or provider connectivity (the live synthetic-canary run in the change record covers
connectivity). Every double is labelled ``UNIT-TEST DOUBLE`` where it is defined.

The canary values below are synthetic and are used only to prove that content never reaches a model call, a
persisted document, a log line or a response.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# --------------------------------------------------------------------------------------------- synthetic canaries
SSN = "000-12-3456"
EMAIL = "canary.user@example.test"
PHONE = "(555) 010-0199"
NAME = "Jane Canary"
ACCOUNT = "Account number 000123456789"
#: One sentence carrying every canary. It never leaves a unit test.
RAW_TEXT = (
    f"My name is {NAME}, my SSN is {SSN}, my email is {EMAIL} and my phone is {PHONE}. "
    "I would like to talk about my retirement income and how much risk I can take."
)
CANARIES = (SSN, EMAIL, "555) 010-0199", NAME, "Canary")

_ENV_PREFIXES = (
    "ENVIRONMENT", "OBS_", "ALLOW_", "AUTH_", "AZURE_", "COSMOS", "SPEECH_", "LANGUAGE_", "APIM_", "MODEL_",
    "COMPLIANCE_", "REQUIRE_", "PII_", "ADVISOR_", "FOUNDRY_", "ENABLE_", "SENTIMENT_", "RECOMMENDATION_",
    "MIN_WORDS", "MAX_", "CORS_", "LLM_", "LOG_LEVEL", "BACKEND_", "FRONTEND_", "OTEL_", "APPLICATIONINSIGHTS",
    "ACCEL_", "OBSERVABILITY_", "DEFAULT_", "ENABLED_", "STATE_",
)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch):
    """Strip every variable the app reads so a developer shell or ``.env`` can never change a test outcome."""
    for name in list(os.environ):
        if name.upper().startswith(_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OBS_EXPORT_MODE", "none")
    _reset_caches()
    yield
    _reset_caches()


def _reset_caches() -> None:
    from accelerator_common.settings import get_settings as shared_settings

    shared_settings.cache_clear()
    import app.infra.settings as settings_module

    settings_module._settings_instance = None
    from app.auth import principal as principal_module

    principal_module._auth_components.cache_clear()


@pytest.fixture
def dev_env(monkeypatch: pytest.MonkeyPatch):
    """Explicit local development (the only mode that may use the sample user or the PII regex fallback)."""
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("OBS_ENVIRONMENT", "local")
    monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", "true")
    _reset_caches()
    return monkeypatch


def make_settings(**overrides: Any):
    """A real ``Settings`` object built from keyword overrides (field names or aliases), without reading ``.env``."""
    from app.infra.settings import Settings

    defaults: Dict[str, Any] = {"environment": "development", "obs_environment": "local"}
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


# --------------------------------------------------------------------------------------------------- credentials
class TokenCred:
    """UNIT-TEST DOUBLE: a synchronous Entra ``TokenCredential`` (never asked for a real token)."""

    def __init__(self) -> None:
        self.calls: List[tuple] = []

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        self.calls.append(scopes)
        return SimpleNamespace(token="unit-test-token", expires_on=4102444800)


class AsyncTokenCred:
    """UNIT-TEST DOUBLE: an ``AsyncTokenCredential``."""

    async def get_token(self, *scopes: str, **kwargs: Any) -> Any:  # pragma: no cover - never called
        return SimpleNamespace(token="unit-test-token", expires_on=4102444800)

    async def close(self) -> None:  # pragma: no cover
        return None


# ---------------------------------------------------------------------------------------------------- fake model
def _system_text(messages: Any) -> str:
    return " ".join((m.text or "") for m in messages if m.role in ("system", "developer")).lower()


def persona_of(messages: Any, options: Any) -> str:
    """The agent persona (instructions) a model call carries, however the client delivers them."""
    return (_system_text(messages) + " " + str((options or {}).get("instructions", ""))).lower()


def user_text(messages: Any) -> str:
    return " ".join((m.text or "") for m in messages if m.role == "user")


def all_call_text(client: Any) -> str:
    """Every byte that reached the (fake) model across all calls: persona + options + user messages."""
    parts: List[str] = []
    for call in client.calls:
        parts.append(persona_of(call["messages"], call["options"]))
        parts.append(user_text(call["messages"]))
        parts.append(repr(call["options"]))
    return "\n".join(parts)


def make_fake_chat_client(reply: Callable[[Any, Any], str]):
    """UNIT-TEST DOUBLE: a GA ``BaseChatClient`` whose model is a local function; it records every call."""
    from agent_framework import BaseChatClient, ChatResponse, Message

    class FakeChatClient(BaseChatClient):
        def __init__(self) -> None:
            super().__init__()
            self.calls: List[Dict[str, Any]] = []

        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            text = reply(messages, options)
            self.calls.append({"stream": stream, "options": dict(options or {}), "messages": list(messages)})

            async def _respond():
                return ChatResponse(messages=[Message(role="assistant", contents=[text])], response_id="fake")

            return _respond()

    return FakeChatClient()


def make_llm(reply: Callable[[Any, Any], str], *, timeout_seconds: float = 30.0):
    """A real ``AdvisorLLM`` over the real ``FoundryRuntimeFactory`` with the fake chat client injected.

    Returns ``(llm, client)``. The factory still performs its real keyless-credential check.
    """
    from accelerator_common.foundry import FoundryRuntimeFactory

    from app.llm import AdvisorLLM

    factory = FoundryRuntimeFactory(project_endpoint="https://project.invalid", credential=TokenCred())
    client = make_fake_chat_client(reply)
    return AdvisorLLM(factory, via_apim=False, timeout_seconds=timeout_seconds, client=client), client


# ----------------------------------------------------------------------------------------- fake Language service
@dataclass
class FakeEntity:
    text: str
    category: str
    offset: int
    length: int
    confidence_score: float = 0.99
    subcategory: Optional[str] = None


@dataclass
class FakePiiResult:
    id: str
    entities: List[FakeEntity] = field(default_factory=list)
    warnings: List[Any] = field(default_factory=list)
    is_error: bool = False
    error: Any = None


class FakeLanguageClient:
    """UNIT-TEST DOUBLE for ``azure.ai.textanalytics.aio.TextAnalyticsClient``.

    It recognises the synthetic person names in ``names`` and ``Organization`` words in ``organizations``; the real
    service's coverage is NOT claimed. ``fail_with`` makes every call raise; ``error_document`` returns a service
    ``DocumentError``; ``warnings`` injects warnings; ``bad_offsets`` returns out-of-range offsets.
    """

    def __init__(
        self,
        names: tuple = (NAME, "Jane Roe", "John Doe"),
        organizations: tuple = ("Acme Corp",),
        *,
        fail_with: Optional[BaseException] = None,
        error_document: bool = False,
        warnings: Optional[List[Any]] = None,
        bad_offsets: bool = False,
    ) -> None:
        self.names = names
        self.organizations = organizations
        self.fail_with = fail_with
        self.error_document = error_document
        self.warnings = warnings or []
        self.bad_offsets = bad_offsets
        self.calls: List[Dict[str, Any]] = []
        self.closed = False

    async def recognize_pii_entities(self, documents, **kwargs: Any):
        self.calls.append({"count": len(documents), "kwargs": dict(kwargs), "texts": [d.text for d in documents]})
        if self.fail_with is not None:
            raise self.fail_with
        results: List[FakePiiResult] = []
        for document in documents:
            result = FakePiiResult(id=document.id, warnings=list(self.warnings), is_error=self.error_document)
            for word in self.names:
                for match in re.finditer(re.escape(word), document.text):
                    offset = 10_000_000 if self.bad_offsets else match.start()
                    result.entities.append(FakeEntity(word, "Person", offset, len(word)))
            for word in self.organizations:
                for match in re.finditer(re.escape(word), document.text):
                    result.entities.append(FakeEntity(word, "Organization", match.start(), len(word)))
            results.append(result)
        return results

    async def close(self) -> None:
        self.closed = True


def make_pii(client: Optional[Any] = None, **kwargs: Any):
    """A real ``PiiRedactionService`` over the fake Language client (managed path) - UNIT-TEST DOUBLE inside."""
    from app.privacy.pii_service import PiiRedactionService

    return PiiRedactionService(client if client is not None else FakeLanguageClient(), **kwargs)


# --------------------------------------------------------------------------------------------- fake Cosmos client
class _NotFoundError(Exception):
    pass


class FakeContainer:
    """UNIT-TEST DOUBLE: in-memory container keyed by ``(id, partition key)``; supports the queries the repo issues."""

    def __init__(self) -> None:
        self.items: Dict[tuple, Dict[str, Any]] = {}
        self.queries: List[Dict[str, Any]] = []
        self.fail: Optional[BaseException] = None

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    async def create_item(self, body: Dict[str, Any]) -> Dict[str, Any]:
        self._check()
        from azure.cosmos.exceptions import CosmosResourceExistsError

        key = (body["id"], body["session_id"])
        if key in self.items:
            raise CosmosResourceExistsError(message="exists")
        self.items[key] = dict(body)
        return body

    async def upsert_item(self, body: Dict[str, Any]) -> Dict[str, Any]:
        self._check()
        self.items[(body["id"], body["session_id"])] = dict(body)
        return body

    async def read_item(self, item: str, partition_key: str) -> Dict[str, Any]:
        self._check()
        try:
            return dict(self.items[(item, partition_key)])
        except KeyError:
            from azure.cosmos.exceptions import CosmosResourceNotFoundError

            raise CosmosResourceNotFoundError(message="nf") from None

    async def delete_item(self, item: str, partition_key: str) -> None:
        self._check()
        if (item, partition_key) not in self.items:
            from azure.cosmos.exceptions import CosmosResourceNotFoundError

            raise CosmosResourceNotFoundError(message="nf")
        del self.items[(item, partition_key)]

    def query_items(self, **kwargs: Any):
        self.queries.append(kwargs)
        params = {p["name"]: p["value"] for p in kwargs.get("parameters", [])}

        async def gen():
            self._check()
            rows = [
                dict(v)
                for v in self.items.values()
                if v.get("data_type") == params.get("@t") and v.get("user_id") == params.get("@u")
                and ("@s" not in params or v.get("status") == params["@s"])
            ]
            rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
            for row in rows[: int(params.get("@n", 50))]:
                yield row

        return gen()


class FakeCosmosClient:
    """UNIT-TEST DOUBLE for ``azure.cosmos.aio.CosmosClient`` (use as ``CosmosStore(client_factory=...)``)."""

    last: Optional["FakeCosmosClient"] = None

    def __init__(self, url: str, credential: Any) -> None:
        self.url, self.credential, self.closed = url, credential, False
        self.containers: Dict[str, FakeContainer] = {}
        self.database_requests: List[str] = []
        FakeCosmosClient.last = self

    def get_database_client(self, name: str):
        self.database_requests.append(name)
        return SimpleNamespace(get_container_client=lambda c: self.containers.setdefault(c, FakeContainer()))

    async def close(self) -> None:
        self.closed = True


async def make_repository(*, require_managed_redaction: bool = True, container: str = "advisor_sessions"):
    """A real ``AdvisorSessionRepository`` over the real ``CosmosStore`` with the fake Cosmos client."""
    from accelerator_common.persistence import CosmosStore

    from app.persistence.advisor_repository import AdvisorSessionRepository

    store = CosmosStore("https://cosmos.invalid", "accelerator_state", AsyncTokenCred(), client_factory=FakeCosmosClient)
    await store.open()
    repository = AdvisorSessionRepository(store, container, require_managed_redaction=require_managed_redaction)
    return repository, store, FakeCosmosClient.last.containers.setdefault(container, FakeContainer())


# ------------------------------------------------------------------------------------------------- log recorder
class LogRecorder:
    """Stands in for a module-level structlog ``logger`` and keeps every ``(level, event, fields)`` it receives."""

    def __init__(self) -> None:
        self.records: List[tuple] = []

    def __getattr__(self, level: str):
        def _record(event: str = "", *args: Any, **fields: Any) -> None:
            self.records.append((level, event, fields))

        return _record

    def text(self) -> str:
        import json

        return json.dumps(self.records, default=str)


def record_logs(monkeypatch: pytest.MonkeyPatch, module: Any, attribute: str = "logger") -> LogRecorder:
    recorder = LogRecorder()
    monkeypatch.setattr(module, attribute, recorder)
    return recorder
