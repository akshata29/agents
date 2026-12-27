"""P01-T02: model roles, alias resolver, reasoning-model rules, planner check, versioned agents."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from accelerator_common.foundry import (
    AgentVersionCache,
    FoundryRuntimeFactory,
    ModelAliasResolver,
    ModelRole,
    build_model_params,
    definition_hash,
    ensure_versioned_agent,
    ensure_versioned_agent_async,
    is_reasoning_model,
    validate_foundry_iq_planner_model,
)
from accelerator_common.foundry.models import DEFAULT_ALIASES, RUNTIME_ROLES, reasoning_completion_budget


def test_roles_and_gateway_dimension() -> None:
    assert [r.value for r in RUNTIME_ROLES] == ["planner", "specialist", "synthesizer", "fast", "router"]
    assert ModelRole.UNKNOWN.value == "unknown"
    assert ModelRole.coerce("  PLANNER ") is ModelRole.PLANNER
    assert ModelRole.coerce("unspecified") is ModelRole.UNKNOWN  # HLD value replaced by 'unknown'
    assert ModelRole.coerce(None) is ModelRole.UNKNOWN
    assert ModelRole.coerce("x" * 500) is ModelRole.UNKNOWN


def test_caldova_defaults() -> None:
    resolver = ModelAliasResolver({})
    assert resolver.resolve(ModelRole.PLANNER) == "gpt-5.4"
    assert resolver.resolve("specialist") == "gpt-5.4"
    assert resolver.resolve(ModelRole.SYNTHESIZER) == "gpt-5.6-sol"
    assert resolver.resolve(ModelRole.FAST) == "gpt-5.4-mini"
    assert resolver.resolve(ModelRole.ROUTER) == "model-router"
    assert resolver.resolve_judge() == "gpt-5.4-mini"
    assert dict(DEFAULT_ALIASES) == {r: resolver.resolve(r) for r in RUNTIME_ROLES}


def test_env_override_and_unknown_role() -> None:
    resolver = ModelAliasResolver({"MODEL_PLANNER": "gpt-5.6-luna", "MODEL_JUDGE": "judge-dep"})
    assert resolver.resolve("planner") == "gpt-5.6-luna"
    assert resolver.resolve_judge() == "judge-dep"
    with pytest.raises(ValueError):
        resolver.resolve("unknown")


@pytest.mark.parametrize("name", ["gpt-5", "gpt-5.4", "gpt-5.6-sol", "gpt-5.4-mini", "o1", "o3-mini", "o4-mini", "model-router"])
def test_reasoning_family(name: str) -> None:
    assert is_reasoning_model(name)


@pytest.mark.parametrize("name", ["gpt-4o", "gpt-4.1", "gpt-4.1-mini", "gpt-35-turbo", "gpt-4"])
def test_classic_family(name: str) -> None:
    assert not is_reasoning_model(name)


def test_unknown_family_fails_safe_and_hint_overrides() -> None:
    assert is_reasoning_model("my-prod-alias")
    assert is_reasoning_model(None)
    assert not is_reasoning_model("my-prod-alias", family="gpt-4o")


def test_no_temperature_rule_all_api_shapes() -> None:
    chat = build_model_params("gpt-5.4", temperature=0.2, top_p=0.9, max_tokens=500, api="chat", seed=7)
    assert chat == {"max_completion_tokens": 4096, "seed": 7}
    resp = build_model_params("gpt-5.4", temperature=0.2, max_tokens=500, api="responses")
    assert resp == {"max_output_tokens": 4096}
    maf = build_model_params("model-router", temperature=0.2, max_tokens=1500, api="maf")
    assert maf == {"max_tokens": 6000}
    classic = build_model_params("gpt-4o", temperature=0.2, max_tokens=500)
    assert classic == {"temperature": 0.2, "max_tokens": 500}


def test_reasoning_floor_and_multiplier() -> None:
    assert reasoning_completion_budget(None) is None
    assert reasoning_completion_budget(20) == 4096  # ticker extraction
    assert reasoning_completion_budget(1500) == 6000
    assert reasoning_completion_budget(4096) == 4096
    assert reasoning_completion_budget(16000) == 16000


def test_resolver_params_for_role() -> None:
    resolver = ModelAliasResolver({"MODEL_FAST": "my-fast", "MODEL_FAST_FAMILY": "gpt-4o"})
    assert resolver.params_for("fast", temperature=0.3, max_tokens=100) == {"temperature": 0.3, "max_tokens": 100}
    assert not resolver.is_reasoning("fast")
    assert ModelAliasResolver({}).params_for("synthesizer", temperature=0.3, max_tokens=100) == {"max_completion_tokens": 4096}


@pytest.mark.parametrize("name", ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "gpt-5.4", "gpt-5.6-sol", "gpt-5-mini"])
def test_foundry_iq_planner_accepts_supported_families(name: str) -> None:
    assert validate_foundry_iq_planner_model(name).ok


@pytest.mark.parametrize("name", ["gpt-35-turbo", "o3-mini", "model-router", "text-embedding-3-large", "", None])
def test_foundry_iq_planner_rejects_other_families(name: Any) -> None:
    result = validate_foundry_iq_planner_model(name)
    assert not result.ok and result.reason
    assert validate_foundry_iq_planner_model("anything", family="gpt-5").ok


def test_planner_validation_fail_closed_when_required() -> None:
    assert ModelAliasResolver({}).validate_planner().ok
    bad = ModelAliasResolver({"MODEL_PLANNER": "o3-mini"}, require_planner_validation=True)
    with pytest.raises(ValueError):
        bad.validate_planner()
    assert not ModelAliasResolver({"MODEL_PLANNER": "o3-mini"}).validate_planner().ok

class _TokenCred:
    """Minimal ``TokenCredential`` (Entra) test double."""

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:  # pragma: no cover - never called
        raise NotImplementedError


# ---- factory ---------------------------------------------------------------------------------


def test_via_apim_is_the_only_header_setter() -> None:
    factory = FoundryRuntimeFactory(project_endpoint="https://p", credential=_TokenCred(), apim_endpoint="https://apim")
    assert factory.headers_for("planner", via_apim=False) == {}
    assert factory.headers_for("planner", via_apim=True) == {"x-model-role": "planner"}
    assert factory.headers_for("not-a-role", via_apim=True) == {"x-model-role": "unknown"}
    assert factory.headers_for("  FAST ", via_apim=True) == {"x-model-role": "fast"}


def test_create_chat_client_uses_verified_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Fake:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    import agent_framework.foundry as foundry_mod

    monkeypatch.setattr(foundry_mod, "FoundryChatClient", _Fake)
    cred = _TokenCred()
    factory = FoundryRuntimeFactory(project_endpoint="https://p", credential=cred, apim_endpoint="https://apim")
    factory.create_chat_client("synthesizer")
    assert captured["model"] == "gpt-5.6-sol" and captured["project_endpoint"] == "https://p"
    assert captured["credential"] is cred and captured["default_headers"] is None
    factory.create_chat_client("planner", via_apim=True)
    assert captured["project_endpoint"] == "https://apim" and captured["default_headers"] == {"x-model-role": "planner"}
    with pytest.raises(ValueError):
        FoundryRuntimeFactory(project_endpoint="https://p", credential=cred).create_chat_client("fast", via_apim=True)


def test_build_agent_applies_reasoning_options(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Chat:
        pass

    factory = FoundryRuntimeFactory(project_endpoint="https://p", credential=_TokenCred())
    agent = factory.build_agent("specialist", name="sec", instructions="Be brief.", client=_Chat(), temperature=0.2, max_tokens=500)
    assert agent.name == "sec"
    assert agent.default_options.get("max_tokens") == 4096
    assert "temperature" not in agent.default_options


# ---- M-09 keyless credentials / M-10 header + hash hardening --------------------------------------


def _key_credentials() -> list[Any]:
    from azure.core.credentials import AzureKeyCredential, AzureNamedKeyCredential, AzureSasCredential

    return [AzureKeyCredential("k"), AzureSasCredential("sig"), AzureNamedKeyCredential("n", "k")]


@pytest.mark.parametrize("bad", ["key", b"key", {"masterKey": "x"}, None, object()])
def test_factory_rejects_non_token_credentials(bad: Any) -> None:
    from accelerator_common.identity import KeylessCredentialRequired

    with pytest.raises(KeylessCredentialRequired):
        FoundryRuntimeFactory(project_endpoint="https://p", credential=bad)


def test_factory_and_project_client_reject_azure_key_credentials() -> None:
    from accelerator_common.foundry import build_async_project_client, build_project_client
    from accelerator_common.identity import KeylessCredentialRequired

    for cred in _key_credentials():
        with pytest.raises(KeylessCredentialRequired):
            FoundryRuntimeFactory(project_endpoint="https://p", credential=cred)
        with pytest.raises(KeylessCredentialRequired):
            build_project_client("https://p", cred)
        with pytest.raises(KeylessCredentialRequired):
            build_async_project_client("https://p", cred)


def test_chat_client_kwargs_cannot_smuggle_key_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_framework.foundry as foundry_mod
    from accelerator_common.identity import KeylessCredentialRequired

    monkeypatch.setattr(foundry_mod, "FoundryChatClient", lambda **kw: SimpleNamespace(**kw))
    factory = FoundryRuntimeFactory(project_endpoint="https://p", credential=_TokenCred())
    with pytest.raises(KeylessCredentialRequired):
        factory.create_chat_client("fast", credential=_key_credentials()[0])


def test_caller_cannot_spoof_model_role_header(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_framework.foundry as foundry_mod

    captured: dict[str, Any] = {}
    monkeypatch.setattr(foundry_mod, "FoundryChatClient", lambda **kw: captured.update(kw))
    factory = FoundryRuntimeFactory(project_endpoint="https://p", credential=_TokenCred(), apim_endpoint="https://apim")

    factory.create_chat_client(
        "fast", via_apim=True, default_headers={"X-Model-Role": "planner", "x-model-role": "synthesizer", "x-trace": "1"}
    )
    assert captured["default_headers"] == {"x-trace": "1", "x-model-role": "fast"}

    # direct (non-APIM) path never forwards a caller-supplied role either
    factory.create_chat_client("fast", default_headers={"x-model-role": "planner", "x-trace": "1"})
    assert captured["default_headers"] == {"x-trace": "1"}


def test_definition_hash_covers_tool_names_and_descriptions() -> None:
    class _Tool:
        def __init__(self, name: str, description: str) -> None:
            self.name, self.description = name, description

    base = definition_hash("m", "i", None, [_Tool("search", "find docs")])
    assert base == definition_hash("m", "i", None, [_Tool("search", "find docs")])
    assert base != definition_hash("m", "i", None, [_Tool("search", "find DOCS")])  # description edit
    assert base != definition_hash("m", "i", None, [_Tool("lookup", "find docs")])  # rename
    assert base != definition_hash("m", "i", None, None)
    schema_a = [{"name": "t", "description": "d1"}]
    assert definition_hash("m", "i", schema_a) != definition_hash("m", "i", [{"name": "t", "description": "d2"}])


def test_ensure_versioned_agent_new_version_when_tool_description_changes() -> None:
    class _Tool:
        def __init__(self, description: str) -> None:
            self.name, self.description = "search", description

    client = SimpleNamespace(agents=_Versions())
    cache = AgentVersionCache()
    kw: dict[str, Any] = dict(name="a", model="m", instructions="i", cache=cache)
    import accelerator_common.foundry.client_factory as cf

    original = cf._prompt_definition
    cf._prompt_definition = lambda model, instructions, tools: SimpleNamespace(model=model, tools=tools)  # type: ignore[assignment]
    try:
        assert ensure_versioned_agent(client, tools=[_Tool("v1")], **kw).created
        assert not ensure_versioned_agent(client, tools=[_Tool("v1")], **kw).created
        assert ensure_versioned_agent(client, tools=[_Tool("v2")], **kw).created
    finally:
        cf._prompt_definition = original  # type: ignore[assignment]


# ---- ensure_versioned_agent -------------------------------------------------------------------


class _Versions:
    def __init__(self, latest: Any = None) -> None:
        self.latest = latest
        self.created: list[dict[str, Any]] = []

    def list_versions(self, name: str, **kwargs: Any):
        return iter([self.latest] if self.latest else [])

    def create_version(self, name: str, **kwargs: Any):
        self.created.append({"name": name, **kwargs})
        obj = SimpleNamespace(version=str(len(self.created)), metadata=kwargs.get("metadata"))
        self.latest = obj
        return obj


def test_definition_hash_is_stable_and_sensitive() -> None:
    a = definition_hash("gpt-5.4", "hi", [{"name": "t"}])
    assert a == definition_hash("gpt-5.4", "hi", [{"name": "t"}])
    assert len(a) == 64
    assert a != definition_hash("gpt-5.6-sol", "hi", [{"name": "t"}])
    assert a != definition_hash("gpt-5.4", "hi!", [{"name": "t"}])
    assert a != definition_hash("gpt-5.4", "hi", [{"name": "u"}])
    assert definition_hash("m", "i", None) == definition_hash("m", "i", [])


def test_ensure_versioned_agent_no_churn() -> None:
    client = SimpleNamespace(agents=_Versions())
    cache = AgentVersionCache()
    first = ensure_versioned_agent(client, name="planner", model="gpt-5.4", instructions="x", tools_schema=[], cache=cache)
    assert first.created and first.version == "1" and first.reason == "created"
    for _ in range(25):  # simulated app restarts / per-start calls
        again = ensure_versioned_agent(client, name="planner", model="gpt-5.4", instructions="x", tools_schema=[], cache=cache)
        assert not again.created
    assert len(client.agents.created) == 1
    # a fresh process (empty cache) still finds the hash on the latest version
    fresh = ensure_versioned_agent(client, name="planner", model="gpt-5.4", instructions="x", tools_schema=[], cache=AgentVersionCache())
    assert not fresh.created and fresh.reason == "unchanged"
    changed = ensure_versioned_agent(client, name="planner", model="gpt-5.4", instructions="y", tools_schema=[], cache=cache)
    assert changed.created and len(client.agents.created) == 2


def test_ensure_versioned_agent_async() -> None:
    class _AsyncVersions(_Versions):
        def list_versions(self, name: str, **kwargs: Any):
            items = [self.latest] if self.latest else []

            async def _gen():
                for item in items:
                    yield item

            return _gen()

        async def create_version(self, name: str, **kwargs: Any):  # type: ignore[override]
            return super().create_version(name, **kwargs)

    client = SimpleNamespace(agents=_AsyncVersions())
    cache = AgentVersionCache()

    async def run() -> None:
        a = await ensure_versioned_agent_async(client, name="a", model="m", instructions="i", cache=cache)
        b = await ensure_versioned_agent_async(client, name="a", model="m", instructions="i", cache=AgentVersionCache())
        assert a.created and not b.created

    asyncio.run(run())
    assert len(client.agents.created) == 1
