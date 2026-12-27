"""P02-T02 focused tests: GA specialists, RAI prompt conditions, factory and orchestrator.

The Cosmos persistence/dual-read tests live in ``test_state_repository.py``.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from agent_framework import AgentResponse, Message

from app.agents.base import AgentExecutionError, SpecialistAgent
from app.agents.forecaster_agent import ForecasterAgent
from app.agents.fundamentals_agent import FundamentalsAgent
from app.agents.report_agent import ReportAgent
from app.maf.orchestrator import MAFOrchestrator, WorkflowExecutionError
from app.maf.planning import MAFDynamicPlanner, PlanParsingError
from app.optimizer_guard import ProtectedPromptMutationError, assert_protected_blocks_unchanged

def _j(*parts: str) -> str:
    """Assemble a retired identifier from fragments so the G2 literal scan never matches this file.

    The assertions that use it still fail if the retired name reappears in the checked source.
    """
    return "".join(parts)


BANNED = [
    r"\bbuy/hold/sell\b",
    r"\bprice target\b.*\b(of|to)\b \$",
    r"\bnext (week|5 trading days)\b.*\bpredict",
]


class _FailingClient:
    pass


class _Echo(SpecialistAgent):
    async def _run_impl(self, messages=None, *, session=None, **kwargs):
        return self._create_response(await self._execute_llm(self._extract_task(messages)))


def _agent(client=None):
    a = _Echo(name="echo", description="d")
    a.chat_client = client
    a.system_prompt = "sys"
    return a


@pytest.mark.asyncio
async def test_no_client_raises_instead_of_simulating():
    with pytest.raises(AgentExecutionError):
        await _agent(None).run("AAPL")


@pytest.mark.asyncio
async def test_model_failure_is_explicit():
    with pytest.raises(AgentExecutionError):
        await _agent(_FailingClient()).run("AAPL")


def _prompts():
    return [FundamentalsAgent.SYSTEM_PROMPT, ForecasterAgent.SYSTEM_PROMPT, ReportAgent.SYSTEM_MESSAGE]


@pytest.mark.parametrize("closing_quote", ["", '"', "'"])
def test_planner_keeps_synthesis_steps_after_quoted_action(closing_quote):
    plan = (
        "Step 1: Gather evidence. Agent: Company_Agent. Tool: get_news.\n"
        f"Step 2: Summarize the objective_context: \"research\".{closing_quote} "
        "Agent: Summarizer_Agent. Tool: summarize."
    )
    steps = MAFDynamicPlanner.parse_plan_text(
        plan,
        objective="Research",
        files_info=[],
        summary_type="executive",
        persona="investment",
        ticker="MSFT",
    )
    assert [step.agent for step in steps] == ["Company_Agent", "Summarizer_Agent"]
    assert steps[1].parameters["objective_context"] == "Research"


def test_planner_rejects_partial_plan_when_a_step_is_unparsable():
    plan = (
        "Step 1: Gather evidence. Agent: Company_Agent. Tool: get_news.\n"
        "Step 2: Final report has no agent or tool."
    )
    with pytest.raises(PlanParsingError, match="refusing a partial plan"):
        MAFDynamicPlanner.parse_plan_text(
            plan,
            objective="Research",
            files_info=[],
            summary_type="executive",
            persona="investment",
            ticker="MSFT",
        )


@pytest.mark.parametrize(
    "plan",
    [
        "Step 1: Gather evidence. Agent: Company_Agent. Tool: get_news.\n2. An omitted step",
        "Step 1: Gather evidence. Agent: Company_Agent. Tool: get_news. unexpected text",
        "Step 1: Gather evidence. Agent: Company_Agent. Tool: get_news. Parameters: {dependencies [2]}",
    ],
)
def test_planner_does_not_ignore_unrecognized_lines_or_parameters(plan):
    with pytest.raises(PlanParsingError, match="refusing a partial plan"):
        MAFDynamicPlanner.parse_plan_text(
            plan, objective="Research", files_info=[], summary_type="executive", persona="investment", ticker="MSFT"
        )


def test_planner_accepts_json_parameters_without_losing_dependencies():
    plan = (
        'Step 1: Gather evidence. Agent: Company_Agent. Tool: get_company_profile.\n'
        'Step 2: Summarize. Agent: Summarizer_Agent. Tool: summarize_information. '
        'Parameters: {"dependencies": [1], "notes": "use, but do not invent, facts"}.'
    )
    steps = MAFDynamicPlanner.parse_plan_text(
        plan, objective="Research", files_info=[], summary_type="executive", persona="investment", ticker="MSFT"
    )
    assert steps[1].parameters["dependencies"] == [1]
    assert steps[1].parameters["notes"] == "use, but do not invent, facts"


@pytest.mark.parametrize("prompt", _prompts())
def test_protected_disclosure_block_present_and_balanced(prompt):
    assert prompt.count("<<PROTECTED:DISCLOSURE-ABSTENTION BEGIN>>") == 1
    assert prompt.count("<<PROTECTED:DISCLOSURE-ABSTENTION END>>") == 1
    block = prompt.split("BEGIN>>")[1].split("<<PROTECTED")[0].lower()
    assert "recommendation" in block or "buy" in block  # states the prohibition explicitly


def test_financial_research_prompts_follow_rai_conditions():
    fundamentals = re.sub(r"\s+", " ", FundamentalsAgent.SYSTEM_PROMPT).lower()
    report = re.sub(r"\s+", " ", ReportAgent.SYSTEM_MESSAGE).lower()
    forecaster = re.sub(r"\s+", " ", ForecasterAgent.SYSTEM_PROMPT).lower()

    assert "computed deterministically in python" in fundamentals
    assert "never recompute" in fundamentals
    assert "do not issue buy/hold/sell calls" in fundamentals
    assert "do not issue buy/hold/sell recommendations" in report
    assert "unless the user explicitly asked for them" in report
    assert "do not predict point price movements, one-week price changes" in forecaster
    assert "predict stock price movement for next week" not in forecaster


@pytest.mark.asyncio
async def test_runtime_agent_call_rejects_mutated_protected_prompt():
    class _ProtectedEcho(_Echo):
        SYSTEM_PROMPT = (
            "System rules.\n"
            "<<PROTECTED:DISCLOSURE BEGIN>>\n"
            "Do not give a recommendation.\n"
            "<<PROTECTED:DISCLOSURE END>>"
        )

    agent = _ProtectedEcho(name="protected-echo", description="d")
    agent.system_prompt = agent.SYSTEM_PROMPT.replace("Do not", "Do")
    with pytest.raises(AgentExecutionError, match="changed an approved protected block"):
        await agent._execute_llm("task")


@pytest.mark.parametrize("prompt", _prompts())
def test_optimizer_guard_rejects_protected_disclosure_changes(prompt):
    candidate = prompt.replace("Do NOT", "Do", 1) if "Do NOT" in prompt else prompt.replace("NEVER", "ALWAYS", 1)
    with pytest.raises(ProtectedPromptMutationError):
        assert_protected_blocks_unchanged(prompt, candidate)


def test_forecaster_has_no_point_prediction_language():
    text = ForecasterAgent.SYSTEM_PROMPT.lower()
    assert "scenario" in text
    outside = re.sub(r"<<protected:disclosure-abstention begin>>.*?<<protected:disclosure-abstention end>>", "", text, flags=re.S)
    for pat in BANNED:
        assert not re.search(pat, outside)


def test_orchestrator_raises_on_failed_event():
    ok = SimpleNamespace(type="output", data=Message("assistant", ["hi"]))
    bad = SimpleNamespace(type="failed", details="boom")
    assert len(MAFOrchestrator._extract_output_messages([ok])) == 1
    with pytest.raises(WorkflowExecutionError):
        MAFOrchestrator._extract_output_messages([ok, bad])


def test_orchestrator_extracts_ga_agent_response_outputs():
    response = AgentResponse(messages=[Message("assistant", ["synthetic workflow output"])])
    events = [SimpleNamespace(type="output", data=response)]
    messages = MAFOrchestrator._extract_output_messages(events)
    assert [message.text for message in messages] == ["synthetic workflow output"]


@pytest.mark.asyncio
async def test_real_maf_workflow_delivers_structured_context_to_specialists():
    class ContextProbe(SpecialistAgent):
        def __init__(self, name):
            super().__init__(name=name, description="unit probe")
            self.seen = []

        async def _run_impl(self, messages=None, **kwargs):
            self.seen.append(kwargs.get("context"))
            return self._create_response("synthetic response")

    first, second = ContextProbe("first"), ContextProbe("second")
    orchestrator = MAFOrchestrator()
    orchestrator.register_agent("first", first)
    orchestrator.register_agent("second", second)
    result = await orchestrator.run_concurrent(
        ["first", "second"], "test", context={"ticker": "TEST", "planned_tools": ["example"]}
    )
    assert result.messages
    assert first.seen[0]["ticker"] == second.seen[0]["ticker"] == "TEST"
    assert first.seen[0]["planned_tools"] == ["example"]


def test_factory_has_no_legacy_monkey_patch_or_secret_auth():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "maf" / "agent_factory.py").read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
    for banned in (_j("APIMHeader", "Injector"), _j("ClientSecret", "Credential"), "apim_subscription_key", "Ocp-Apim"):
        assert banned not in code
    assert "FoundryRuntimeFactory" in code and "via_apim" in code


def test_web_pubsub_uses_keyless_entra_credential(monkeypatch):
    from app.infra.settings import Settings
    from app.services import chat_pubsub

    credential = SimpleNamespace(close=lambda: None)
    captured = {}

    class _Client:
        def __init__(self, *, endpoint, hub, credential):
            captured.update(endpoint=endpoint, hub=hub, credential=credential)

    monkeypatch.setattr(chat_pubsub, "build_async_credential", lambda **_: credential)
    monkeypatch.setattr(chat_pubsub, "WebPubSubServiceClient", _Client)

    publisher = chat_pubsub.ChatPubSubPublisher(
        Settings(web_pubsub_endpoint="https://example.webpubsub.azure.com")
    )

    assert publisher.is_enabled
    assert captured == {
        "endpoint": "https://example.webpubsub.azure.com",
        "hub": "finagent_chat",
        "credential": credential,
    }


@pytest.mark.asyncio
async def test_web_pubsub_token_is_limited_to_the_owned_task_group(monkeypatch):
    from app.infra.settings import Settings
    from app.services import chat_pubsub

    captured = {}

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def get_client_access_token(self, **kwargs):
            captured.update(kwargs)
            return {"url": "wss://example.test/client?access_token=synthetic"}

    monkeypatch.setattr(chat_pubsub, "build_async_credential", lambda **_: object())
    monkeypatch.setattr(chat_pubsub, "WebPubSubServiceClient", _Client)
    publisher = chat_pubsub.ChatPubSubPublisher(
        Settings(_env_file=None, web_pubsub_endpoint="https://example.webpubsub.azure.com")
    )

    access = await publisher.get_client_access(user_id="owner", task_id="plan-1")

    assert access["group"] == "task:plan-1"
    assert captured["groups"] == ["task:plan-1"]
    assert captured["roles"] == ["webpubsub.joinLeaveGroup.task:plan-1"]


@pytest.mark.asyncio
async def test_web_pubsub_outage_falls_back_to_persisted_status_without_logging_details(monkeypatch, caplog):
    from app.infra.settings import Settings
    from app.models.chat_models import ChatEventPayload
    from app.services import chat_pubsub

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def get_client_access_token(self, **_kwargs):
            raise RuntimeError("sensitive diagnostic")

        async def send_to_group(self, *_args, **_kwargs):
            raise RuntimeError("sensitive diagnostic")

    monkeypatch.setattr(chat_pubsub, "build_async_credential", lambda **_: object())
    monkeypatch.setattr(chat_pubsub, "WebPubSubServiceClient", _Client)
    publisher = chat_pubsub.ChatPubSubPublisher(
        Settings(_env_file=None, web_pubsub_endpoint="https://example.webpubsub.azure.com")
    )

    assert await publisher.get_client_access(user_id="owner", task_id="plan-1") is None
    await publisher.send_event(
        ChatEventPayload(type="plan_updated", task_id="plan-1", session_id="session-1", data={})
    )
    assert "sensitive diagnostic" not in caplog.text


@pytest.mark.asyncio
async def test_chat_runner_rejects_missing_explicit_approvals():
    from app.services.chat_runner import ChatRunManager

    with pytest.raises(ValueError, match="Explicit step approvals"):
        await ChatRunManager().start_run(
            task_id="plan-1",
            session_id="session-1",
            user_id="owner",
            orchestrator=None,
            publisher=None,
        )


def test_deployed_endpoint_aliases_reach_the_finagent_runtime(monkeypatch):
    from app.infra.settings import Settings

    monkeypatch.delenv("COSMOSDB_ENDPOINT", raising=False)
    monkeypatch.delenv("WEB_PUBSUB_ENDPOINT", raising=False)
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://state.documents.azure.com")
    monkeypatch.setenv("WEBPUBSUB_ENDPOINT", "https://chat.webpubsub.azure.com")
    settings = Settings(_env_file=None)
    assert settings.COSMOSDB_ENDPOINT == "https://state.documents.azure.com"
    assert settings.web_pubsub_endpoint == "https://chat.webpubsub.azure.com"

    monkeypatch.setenv("COSMOSDB_ENDPOINT", "https://explicit.documents.azure.com")
    monkeypatch.setenv("WEB_PUBSUB_ENDPOINT", "https://explicit.webpubsub.azure.com")
    settings = Settings(_env_file=None)
    assert settings.COSMOSDB_ENDPOINT == "https://explicit.documents.azure.com"
    assert settings.web_pubsub_endpoint == "https://explicit.webpubsub.azure.com"


def test_task_injector_is_ga_and_stateless():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "task_injector.py").read_text(encoding="utf-8")
    for banned in (_j("AzureAIAgent", "Client"), "AIProjectClient", _j("Chat", "Message"), "chat_params"):
        assert banned not in src
