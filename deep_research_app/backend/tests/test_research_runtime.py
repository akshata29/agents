"""``ResearchRuntime`` (the seam over the shared ``FoundryRuntimeFactory``) - UNIT-TEST DOUBLES.

The chat client is a local function (``conftest.make_fake_chat_client``); nothing here talks to a provider. What
these tests do prove is the wiring the cutover promises: roles come from the shared alias catalog, reasoning-class
aliases lose ``temperature`` and get a completion budget through the *shared* resolver, a gateway-routed runtime is
stateless (``store=False``), and a model failure never carries prompt or provider text.
"""

from __future__ import annotations

import pytest
from accelerator_common.foundry import FoundryRuntimeFactory, ModelRole
from conftest import TokenCred, make_fake_chat_client, make_runtime

from app.maf.settings import Settings
from app.services.research_runtime import (
    ResearchConfigError,
    ResearchModelError,
    ResearchRuntime,
    parse_json_value,
)


def test_role_for_deployment_maps_aliases_with_specialist_winning_ties(runtime):
    # planner and specialist share ``gpt-5.4`` by default: the workhorse role wins the tie.
    assert runtime.role_for_deployment("gpt-5.4") is ModelRole.SPECIALIST
    assert runtime.role_for_deployment("GPT-5.4-MINI") is ModelRole.FAST
    assert runtime.role_for_deployment("gpt-5.6-sol") is ModelRole.SYNTHESIZER
    assert runtime.role_for_deployment("model-router") is ModelRole.ROUTER


def test_role_for_deployment_accepts_role_names_and_falls_back_to_specialist(runtime):
    assert runtime.role_for_deployment("planner") is ModelRole.PLANNER
    assert runtime.role_for_deployment("no-such-deployment") is ModelRole.SPECIALIST
    assert runtime.role_for_deployment("") is ModelRole.SPECIALIST
    assert runtime.role_for_deployment(None) is ModelRole.SPECIALIST


def test_aliases_are_the_shared_catalog_and_reasoning_classification_is_shared(runtime):
    aliases = runtime.aliases
    assert aliases["synthesizer"] == "gpt-5.6-sol"
    assert aliases["fast"] == "gpt-5.4-mini"
    assert runtime.deployment_for_role(ModelRole.SPECIALIST) == "gpt-5.4"
    assert runtime.is_reasoning(ModelRole.SPECIALIST) is True


@pytest.mark.asyncio
async def test_reasoning_alias_drops_temperature_and_gets_a_budget_from_the_shared_resolver(fake_client, runtime):
    answer = await runtime.ask(
        ModelRole.SPECIALIST,
        name="Probe",
        instructions="You are a probe.",
        prompt="hello",
        purpose="probe",
        temperature=0.7,
        max_tokens=500,
    )

    assert answer == "draft output"
    options = fake_client.calls[-1]["options"]
    assert "temperature" not in options  # reasoning-class aliases reject sampling parameters
    assert options["max_tokens"] >= 4096  # legacy small budgets are floored so reasoning cannot starve the answer


@pytest.mark.asyncio
async def test_a_gateway_routed_runtime_is_stateless():
    client = make_fake_chat_client()
    factory = FoundryRuntimeFactory(
        project_endpoint="https://project.invalid",
        credential=TokenCred(),
        apim_gateway_url="https://gateway.invalid",
        apim_audience_scope="api://gateway-audience/.default",
    )
    gateway_runtime = ResearchRuntime(factory, client=client)
    assert gateway_runtime.via_apim is True

    await gateway_runtime.ask(
        ModelRole.FAST, name="Probe", instructions="You are a probe.", prompt="hello", purpose="probe"
    )

    assert client.calls[-1]["options"].get("store") is False


@pytest.mark.asyncio
async def test_a_direct_project_runtime_does_not_claim_gateway_routing(fake_client, runtime):
    assert runtime.via_apim is False
    await runtime.ask(ModelRole.FAST, name="Probe", instructions="You are a probe.", prompt="hi", purpose="probe")
    assert "store" not in fake_client.calls[-1]["options"]


@pytest.mark.asyncio
async def test_unknown_role_falls_back_to_specialist(fake_client, runtime):
    agent = runtime.build_agent("definitely-not-a-role", name="Probe", instructions="You are a probe.")
    assert (await runtime.run_text(agent, "hello", purpose="probe")) == "draft output"


@pytest.mark.asyncio
async def test_a_model_failure_is_typed_and_carries_no_prompt_or_provider_text():
    secret_prompt = "PROMPT-WITH-CONFIDENTIAL-FIGURES-123"

    def boom(messages, options):
        raise RuntimeError("provider said: " + secret_prompt)

    failing = make_runtime(boom)

    with pytest.raises(ResearchModelError) as raised:
        await failing.ask(
            ModelRole.SPECIALIST,
            name="Probe",
            instructions="You are a probe.",
            prompt=secret_prompt,
            purpose="Synthesize research findings",
        )

    message = str(raised.value)
    assert message.startswith("Synthesize research findings: model call failed (")
    assert secret_prompt not in message
    assert "provider said" not in message


@pytest.mark.asyncio
async def test_an_empty_model_answer_is_an_error_not_an_empty_string():
    empty = make_runtime(lambda messages, options: "   ")
    with pytest.raises(ResearchModelError, match="returned no text"):
        await empty.ask(ModelRole.FAST, name="Probe", instructions="You are a probe.", prompt="hi", purpose="probe")


def test_from_settings_requires_a_model_endpoint_or_gateway(monkeypatch):
    with pytest.raises(ResearchConfigError) as raised:
        ResearchRuntime.from_settings(Settings(), credential=TokenCred())
    assert "APIM_GATEWAY_URL" in str(raised.value)  # names the settings, never a value


def test_from_settings_builds_a_keyless_gateway_runtime(monkeypatch):
    monkeypatch.setenv("APIM_GATEWAY_URL", "https://gateway.invalid")
    monkeypatch.setenv("APIM_AUDIENCE_SCOPE", "api://gateway-audience/.default")
    monkeypatch.setenv("MODEL_SPECIALIST", "custom-specialist")

    built = ResearchRuntime.from_settings(Settings(), credential=TokenCred())

    assert built.via_apim is True
    assert built.deployment_for_role(ModelRole.SPECIALIST) == "custom-specialist"


def test_a_gateway_without_a_scope_or_audience_is_refused_not_guessed(monkeypatch):
    monkeypatch.setenv("APIM_GATEWAY_URL", "https://gateway.invalid")
    with pytest.raises(ValueError, match="audience scope"):
        ResearchRuntime.from_settings(Settings(), credential=TokenCred())


def test_a_gateway_audience_derives_the_default_scope(monkeypatch):
    monkeypatch.setenv("APIM_GATEWAY_URL", "https://gateway.invalid")
    monkeypatch.setenv("APIM_GATEWAY_AUDIENCE", "api://gateway-audience")
    assert Settings().resolved_apim_audience_scope() == "api://gateway-audience/.default"
    assert ResearchRuntime.from_settings(Settings(), credential=TokenCred()).via_apim is True


@pytest.mark.parametrize(
    "text, expected",
    [
        ('["a", "b"]', ["a", "b"]),
        ('```json\n["a"]\n```', ["a"]),
        ('Here you go: {"k": 1} thanks', {"k": 1}),
        ('noise [not json] then ["ok"]', ["ok"]),
    ],
)
def test_parse_json_value_is_tolerant_of_fences_and_prose(text, expected):
    assert parse_json_value(text) == expected


@pytest.mark.parametrize("text", ["", "no json here", "[unterminated"])
def test_parse_json_value_raises_value_error_when_there_is_no_json(text):
    with pytest.raises(ValueError):
        parse_json_value(text)
