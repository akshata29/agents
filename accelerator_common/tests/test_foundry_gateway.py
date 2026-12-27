"""P02-T01: shared APIM AI-gateway client builder (``Gateway.Invoke`` bearer + ``x-model-role``)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from accelerator_common.foundry import (
    FoundryRuntimeFactory,
    build_apim_openai_client,
    build_gateway_token_provider,
    normalize_gateway_openai_url,
    resolve_apim_audience_scope,
)
from accelerator_common.identity import KeylessCredentialRequired
from accelerator_common.settings.base import AcceleratorSettings

SCOPE = "71e31b71-2904-50c8-996a-1f4ce5809f60/.default"
GATEWAY = "https://example-accelerator.azure-api.net"


class _SyncCred:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        self.calls.append((scopes, kwargs))
        return SimpleNamespace(token="sync-token")


class _AsyncCred:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        self.calls.append((scopes, kwargs))
        return SimpleNamespace(token="async-token")


def test_scope_resolution() -> None:
    assert resolve_apim_audience_scope(SCOPE) == SCOPE
    assert resolve_apim_audience_scope(None, "api://71e31b71-2904-50c8-996a-1f4ce5809f60") == (
        "api://71e31b71-2904-50c8-996a-1f4ce5809f60/.default"
    )
    with pytest.raises(ValueError):
        resolve_apim_audience_scope("api://x")  # explicit scope must end with /.default
    with pytest.raises(ValueError):
        resolve_apim_audience_scope(None, None)


@pytest.mark.parametrize(
    "given",
    [GATEWAY, GATEWAY + "/", GATEWAY + "/foundry", GATEWAY + "/foundry/", GATEWAY + "/foundry/openai/v1"],
)
def test_gateway_url_normalisation(given: str) -> None:
    assert normalize_gateway_openai_url(given) == GATEWAY + "/foundry/openai/v1"


def test_gateway_url_must_be_https() -> None:
    with pytest.raises(ValueError):
        normalize_gateway_openai_url("http://apim.example")


def test_token_provider_sync_and_async_credentials_forward_scope_and_tenant() -> None:
    sync, aio = _SyncCred(), _AsyncCred()
    assert asyncio.run(build_gateway_token_provider(sync, SCOPE, tenant_id="tid")()) == "sync-token"
    assert asyncio.run(build_gateway_token_provider(aio, SCOPE)()) == "async-token"
    assert sync.calls == [((SCOPE,), {"tenant_id": "tid"})]
    assert aio.calls == [((SCOPE,), {})]


def test_token_provider_rejects_non_token_credentials() -> None:
    with pytest.raises(KeylessCredentialRequired):
        build_gateway_token_provider("a-key", SCOPE)


def test_build_apim_openai_client_wires_base_url_headers_and_model() -> None:
    client = build_apim_openai_client(
        gateway_url=GATEWAY,
        credential=_SyncCred(),
        scope=SCOPE,
        model="gpt-5.4-mini",
        role="fast",
        default_headers={"X-Model-Role": "planner", "x-trace": "1"},
    )
    assert type(client).__name__ == "OpenAIChatClient"
    assert client.model == "gpt-5.4-mini"
    sdk = client.client
    assert str(sdk.base_url).rstrip("/") == GATEWAY + "/foundry/openai/v1"
    headers = {k.lower(): v for k, v in sdk.default_headers.items()}
    assert headers["x-model-role"] == "fast"  # factory-owned, caller spoof dropped
    assert headers["x-trace"] == "1"


def test_factory_via_apim_uses_gateway_client_and_reasoning_options() -> None:
    factory = FoundryRuntimeFactory(
        project_endpoint=None,
        credential=_SyncCred(),
        apim_gateway_url=GATEWAY,
        apim_audience_scope=SCOPE,
        tenant_id="ed533cf4-ad8c-5955-9e26-0443d090376b",
    )
    assert factory.gateway_enabled
    agent = factory.build_agent("fast", name="a", instructions="x", via_apim=True, temperature=0.3, max_tokens=100)
    assert agent.client.model == "gpt-5.4-mini"
    assert "temperature" not in agent.default_options  # reasoning-model rule
    assert agent.default_options["max_tokens"] == 4096


def test_gateway_agents_are_stateless_and_forward_agent_kwargs_and_middleware() -> None:
    from agent_framework import agent_middleware

    @agent_middleware
    async def mw(context: Any, call_next: Any) -> None:
        await call_next()

    factory = FoundryRuntimeFactory(
        project_endpoint=None, credential=_SyncCred(), apim_gateway_url=GATEWAY, apim_audience_scope=SCOPE
    )
    agent = factory.build_agent(
        "fast",
        name="h",
        instructions="x",
        via_apim=True,
        middleware=[mw],
        agent_kwargs={"require_per_service_call_history_persistence": True},
    )
    assert agent.default_options["store"] is False  # stateless pool: never chain previous_response_id
    assert agent.require_per_service_call_history_persistence is True
    assert mw in list(agent.agent_middleware)
    # an explicit caller choice wins; the direct (non-gateway) path never forces store
    explicit = factory.build_agent("fast", name="h", instructions="x", via_apim=True, store=True)
    assert explicit.default_options["store"] is True
    direct = FoundryRuntimeFactory(project_endpoint="https://p", credential=_SyncCred()).build_agent(
        "fast", name="d", instructions="x", client=object()
    )
    assert "store" not in direct.default_options


def test_gateway_without_scope_fails_at_construction() -> None:
    with pytest.raises(ValueError):
        FoundryRuntimeFactory(project_endpoint=None, credential=_SyncCred(), apim_gateway_url=GATEWAY)


def test_factory_rejects_key_credential_for_gateway_override() -> None:
    from azure.core.credentials import AzureKeyCredential

    factory = FoundryRuntimeFactory(
        project_endpoint=None, credential=_SyncCred(), apim_gateway_url=GATEWAY, apim_audience_scope=SCOPE
    )
    with pytest.raises(KeylessCredentialRequired):
        factory.create_chat_client("fast", via_apim=True, credential=AzureKeyCredential("k"))


def test_from_settings_reads_gateway_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APIM_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("APIM_GATEWAY_AUDIENCE", "api://71e31b71-2904-50c8-996a-1f4ce5809f60")
    monkeypatch.setenv("AZURE_TENANT_ID", "tid")
    settings = AcceleratorSettings()
    factory = FoundryRuntimeFactory.from_settings(settings, _SyncCred())
    assert factory.gateway_enabled
    client = factory.create_chat_client("fast", via_apim=True)
    assert client.model == "gpt-5.4-mini"


def test_from_settings_without_gateway_keeps_direct_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIM_GATEWAY_URL", raising=False)
    factory = FoundryRuntimeFactory.from_settings(AcceleratorSettings(), _SyncCred())
    assert not factory.gateway_enabled
    with pytest.raises(ValueError):
        factory.create_chat_client("fast", via_apim=True)  # no apim_endpoint / gateway configured
