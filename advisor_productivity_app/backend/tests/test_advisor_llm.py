"""The keyless GA model seam (``app/llm.py``).

These tests use the labelled UNIT-TEST DOUBLES from ``conftest.py`` (a local chat client, a local token credential).
They prove how the adapter *behaves*; they are not evidence about a real model or about provider connectivity.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import TokenCred, make_llm, make_settings, persona_of, user_text

from app.llm import (
    JSON_OBJECT_FORMAT,
    AdvisorConfigError,
    AdvisorLLM,
    AdvisorModelError,
    parse_json_object,
)

CANARY = "CANARY-PROMPT-TEXT-0451"


# ------------------------------------------------------------------------------------------ parse_json_object
def test_parse_json_object_tolerates_prose_and_code_fences():
    text = 'Sure, here it is:\n```json\n{"a": 1, "b": {"c": [1, 2]}}\n```\nAnything else?'
    assert parse_json_object(text) == {"a": 1, "b": {"c": [1, 2]}}


def test_parse_json_object_skips_broken_braces_and_takes_the_first_object():
    assert parse_json_object('{oops {"ok": true} {"later": 1}') == {"ok": True}


@pytest.mark.parametrize("text", ["", "no json here", "[1, 2, 3]", '"just a string"', "{unterminated"])
def test_parse_json_object_requires_an_object(text):
    with pytest.raises(ValueError):
        parse_json_object(text)


# ------------------------------------------------------------------------------------------------ run_text
async def test_run_text_sends_one_user_message_with_the_persona_and_no_server_side_state():
    llm, client = make_llm(lambda messages, options: "a visible answer")
    agent = llm.build_agent("specialist", name="unit", instructions="Be BRIEF and factual.")
    assert await llm.run_text(agent, "What is a bond?", purpose="unit") == "a visible answer"

    (call,) = client.calls
    assert user_text(call["messages"]) == "What is a bond?"
    assert "be brief and factual" in persona_of(call["messages"], call["options"])
    assert call["options"].get("store") is False  # stateless: nothing retained server side


async def test_store_false_is_the_default_and_a_caller_option_is_passed_through():
    llm, client = make_llm(lambda messages, options: '{"ok": true}')
    agent = llm.build_agent("fast", name="unit", instructions="Return JSON.", response_format=JSON_OBJECT_FORMAT)
    assert await llm.run_json(agent, "go (json)", purpose="unit") == {"ok": True}
    options = client.calls[0]["options"]
    assert options["store"] is False
    assert options["response_format"] == {"type": "json_object"}


async def test_run_json_parses_prose_wrapped_json():
    llm, _ = make_llm(lambda messages, options: 'Result: {"items": [1, 2]}')
    agent = llm.build_agent("fast", name="unit", instructions="x")
    assert await llm.run_json(agent, "p", purpose="unit") == {"items": [1, 2]}


async def test_empty_model_text_is_an_explicit_error():
    llm, _ = make_llm(lambda messages, options: "   ")
    agent = llm.build_agent("fast", name="unit", instructions="x")
    with pytest.raises(AdvisorModelError, match="returned no text"):
        await llm.run_text(agent, "p", purpose="summary_generation")


async def test_non_json_output_is_a_content_free_error():
    llm, _ = make_llm(lambda messages, options: "I could not do that for you, sorry.")
    agent = llm.build_agent("fast", name="unit", instructions="x")
    with pytest.raises(AdvisorModelError) as info:
        await llm.run_json(agent, "p", purpose="entity_extraction")
    assert str(info.value) == "entity_extraction: the model did not return a JSON object"
    assert "sorry" not in str(info.value)


async def test_model_failures_expose_the_type_only_never_the_content():
    def failing(messages, options):
        raise RuntimeError(f"the provider echoed the prompt: {CANARY}")

    llm, _ = make_llm(failing)
    agent = llm.build_agent("fast", name="unit", instructions="x")
    with pytest.raises(AdvisorModelError) as info:
        await llm.run_text(agent, f"prompt containing {CANARY}", purpose="sentiment_analysis")
    message = str(info.value)
    assert message.startswith("sentiment_analysis: model call failed (")
    assert CANARY not in message
    assert info.value.__cause__ is None


async def test_http_status_is_reported_when_the_provider_error_has_one():
    class Throttled(Exception):
        status_code = 429

    def failing(messages, options):
        raise Throttled(CANARY)

    llm, _ = make_llm(failing)
    agent = llm.build_agent("fast", name="unit", instructions="x")
    with pytest.raises(AdvisorModelError) as info:
        await llm.run_text(agent, "p", purpose="unit")
    assert "HTTP 429" in str(info.value)
    assert CANARY not in str(info.value)


async def test_a_slow_model_times_out_as_a_model_error():
    from accelerator_common.foundry import FoundryRuntimeFactory
    from agent_framework import BaseChatClient, ChatResponse, Message

    class SlowClient(BaseChatClient):  # UNIT-TEST DOUBLE
        def _inner_get_response(self, *, messages, stream, options, **kwargs):
            async def late():
                await asyncio.sleep(5)
                return ChatResponse(messages=[Message(role="assistant", contents=["too late"])])

            return late()

    factory = FoundryRuntimeFactory(project_endpoint="https://project.invalid", credential=TokenCred())
    llm = AdvisorLLM(factory, via_apim=False, timeout_seconds=0.05, client=SlowClient())
    agent = llm.build_agent("fast", name="unit", instructions="x")
    with pytest.raises(AdvisorModelError, match="model call failed"):
        await llm.run_text(agent, "p", purpose="unit")


# ----------------------------------------------------------------------------------------------- roles / clients
async def test_roles_share_one_client_and_an_unknown_role_falls_back_to_specialist():
    factory_llm = AdvisorLLM.from_settings(
        make_settings(foundry_project_endpoint="https://project.invalid"), credential=TokenCred()
    )
    try:
        first = factory_llm.build_agent("fast", name="a", instructions="x")
        second = factory_llm.build_agent("fast", name="b", instructions="x")
        other = factory_llm.build_agent("synthesizer", name="c", instructions="x")
        unknown = factory_llm.build_agent("definitely-not-a-role", name="d", instructions="x")
        assert first.client is second.client
        assert other.client is not first.client
        assert sorted(factory_llm._clients) == ["fast", "specialist", "synthesizer"]
        assert unknown.default_options["model"] == factory_llm.deployment_for_role("specialist")
    finally:
        await factory_llm.close()


async def test_an_injected_client_is_never_closed_by_the_adapter():
    llm, client = make_llm(lambda messages, options: "x")
    closed = []
    client.close = lambda: closed.append("closed")  # type: ignore[attr-defined]
    llm.build_agent("fast", name="unit", instructions="x")
    await llm.close()
    assert closed == []


def test_default_aliases_are_the_caldova_ones():
    llm, _ = make_llm(lambda messages, options: "x")
    assert llm.aliases == {
        "planner": "gpt-5.4",
        "specialist": "gpt-5.4",
        "synthesizer": "gpt-5.6-sol",
        "fast": "gpt-5.4-mini",
        "router": "model-router",
    }
    assert llm.deployment_for_role("fast") == "gpt-5.4-mini"


# ------------------------------------------------------------------------------------------------ from_settings
def test_from_settings_refuses_when_no_model_route_is_configured():
    with pytest.raises(AdvisorConfigError):
        AdvisorLLM.from_settings(make_settings(), credential=TokenCred())


def test_from_settings_uses_the_gateway_with_the_factory_owned_role_header():
    settings = make_settings(apim_gateway_url="https://gateway.invalid", apim_audience_scope="api://gateway/.default")
    llm = AdvisorLLM.from_settings(settings, credential=TokenCred())
    assert llm.via_apim is True
    agent = llm.build_agent("fast", name="unit", instructions="x")
    inner = agent.client.client
    assert str(inner.base_url) == "https://gateway.invalid/foundry/openai/v1/"
    assert inner.default_headers["x-model-role"] == "fast"
    assert agent.default_options["store"] is False


def test_from_settings_uses_the_project_endpoint_without_a_gateway():
    llm = AdvisorLLM.from_settings(make_settings(foundry_project_endpoint="https://project.invalid"), credential=TokenCred())
    assert llm.via_apim is False
    agent = llm.build_agent("specialist", name="unit", instructions="x")
    assert type(agent.client).__name__ == "FoundryChatClient"
    assert agent.default_options["store"] is False


class _ClosableCredential(TokenCred):
    def __init__(self) -> None:
        super().__init__()
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


async def test_the_credential_is_closed_only_when_the_adapter_owns_it():
    settings = make_settings(foundry_project_endpoint="https://project.invalid")
    borrowed = _ClosableCredential()
    await AdvisorLLM.from_settings(settings, credential=borrowed).close()
    assert borrowed.closed == 0

    owned = _ClosableCredential()
    llm = AdvisorLLM.from_settings(settings, credential=owned, owns_credential=True)
    await llm.close()
    await llm.close()
    assert owned.closed == 1


def test_a_key_credential_is_rejected_by_the_shared_factory():
    from azure.core.credentials import AzureKeyCredential

    settings = make_settings(foundry_project_endpoint="https://project.invalid")
    with pytest.raises(Exception) as info:
        AdvisorLLM.from_settings(settings, credential=AzureKeyCredential("not-a-real-key"))
    assert "not-a-real-key" not in str(info.value)
