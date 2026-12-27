"""AgentFactory on GA ``Agent`` + ``accelerator_common`` (no live calls)."""

from __future__ import annotations

import pytest
from agent_framework import Agent

from accelerator_common.foundry import FoundryRuntimeFactory
from common.agents import AgentFactory, calculate_metrics, generate_report

from conftest import TokenCred

GATEWAY = "https://example-accelerator.azure-api.net"
SCOPE = "71e31b71-2904-50c8-996a-1f4ce5809f60/.default"


def test_agents_are_ga_agent_with_fast_role_defaults(agent_factory):
    planner = agent_factory.create_planner_agent()
    assert isinstance(planner, Agent)
    assert planner.name == "Planner"
    assert agent_factory.model == "gpt-5.4-mini"  # PATTERNS_MODEL_ROLE default = fast
    assert "temperature" not in planner.default_options  # reasoning-model rule


@pytest.mark.parametrize(
    "factory_method,name",
    [
        ("create_planner_agent", "Planner"),
        ("create_researcher_agent", "Researcher"),
        ("create_writer_agent", "Writer"),
        ("create_reviewer_agent", "Reviewer"),
        ("create_router_agent", "Router"),
        ("create_status_agent", "StatusAgent"),
        ("create_returns_agent", "ReturnsAgent"),
        ("create_support_agent", "SupportAgent"),
        ("create_summarizer_agent", "Summarizer"),
        ("create_pros_cons_agent", "ProsCons"),
        ("create_risk_assessor_agent", "RiskAssessor"),
        ("create_moderator_agent", "Moderator"),
        ("create_validator_agent", "Validator"),
    ],
)
def test_every_factory_method_builds_a_named_agent(agent_factory, factory_method, name):
    agent = getattr(agent_factory, factory_method)()
    assert isinstance(agent, Agent) and agent.name == name


def test_role_env_override_and_validation(monkeypatch, fake_client):
    runtime = FoundryRuntimeFactory(project_endpoint="https://p.invalid", credential=TokenCred())
    monkeypatch.setenv("PATTERNS_MODEL_ROLE", "planner")
    assert AgentFactory(runtime=runtime, chat_client=fake_client).model == "gpt-5.4"
    monkeypatch.setenv("PATTERNS_MODEL_ROLE", "nonsense")
    with pytest.raises(ValueError):
        AgentFactory(runtime=runtime, chat_client=fake_client)


def test_missing_configuration_is_a_clear_error():
    with pytest.raises(ValueError, match="APIM_GATEWAY_URL"):
        AgentFactory()


def test_no_api_key_is_ever_read(monkeypatch):
    """A stray key in the environment must not configure anything (keyless only)."""
    monkeypatch.setenv("AZURE_OPENAI_" + "API_KEY", "should-be-ignored")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://aoai.invalid")
    with pytest.raises(ValueError):
        AgentFactory()


def test_gateway_mode_uses_openai_client_through_apim_and_is_stateless(monkeypatch):
    monkeypatch.setenv("APIM_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("APIM_AUDIENCE_SCOPE", SCOPE)
    monkeypatch.setenv("AZURE_TENANT_ID", "ed533cf4-ad8c-5955-9e26-0443d090376b")
    import accelerator_common.identity.credentials as creds

    monkeypatch.setattr("common.agents.build_credential", lambda: TokenCred())
    del creds
    factory = AgentFactory()
    assert type(factory.chat_client).__name__ == "OpenAIChatClient"
    assert str(factory.chat_client.client.base_url).rstrip("/") == GATEWAY + "/foundry/openai/v1"
    agent = factory.create_writer_agent()
    # stateless pool: never chain through previous_response_id
    assert agent.default_options["store"] is False


def test_derive_forwards_agent_kwargs_and_shares_client(agent_factory):
    derived = agent_factory.derive(require_per_service_call_history_persistence=True)
    assert derived.chat_client is agent_factory.chat_client
    assert derived.create_agent("X", "y").require_per_service_call_history_persistence is True
    assert agent_factory.create_agent("X", "y").require_per_service_call_history_persistence is False


def test_factory_middleware_is_applied_to_agents(fake_client):
    from agent_framework import agent_middleware

    @agent_middleware
    async def mw(context, call_next):
        await call_next()

    runtime = FoundryRuntimeFactory(project_endpoint="https://p.invalid", credential=TokenCred())
    agent = AgentFactory(runtime=runtime, chat_client=fake_client, middleware=[mw]).create_planner_agent()
    assert agent.agent_middleware == [mw] or mw in list(agent.agent_middleware)


def test_tools_are_ga_function_tools():
    assert calculate_metrics.name == "calculate_metrics"
    assert generate_report.name == "generate_report"
    assert calculate_metrics.approval_mode == "never_require"


def test_calculate_metrics_is_a_real_computation():
    assert "Average=2.00" in calculate_metrics.func([1.0, 2.0, 3.0])
    assert calculate_metrics.func([]) == "No data provided for analysis."
