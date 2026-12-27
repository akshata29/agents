"""Approval and status behavior with in-memory test doubles, not live Cosmos evidence."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from types import ModuleType, SimpleNamespace
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents.base import DataUnavailableError
from app.infra.settings import Settings
from app.maf.planning import PlanParsingError, PlanStep
from app.models.task_models import (
    ActionResponse, AgentType, HumanFeedback, HumanFeedbackStatus, InputTask, Plan, PlanApprovalFeedback,
    PlanStatus, Step, StepStatus, plan_approval_digest,
)
from app.routers import orchestration as routes
from app.services.task_orchestrator import (
    ApprovalMismatchError, PlanCoverageError, PlanIntegrityError, StepAlreadyDecidedError, TaskOrchestrator,
    _requests_financial_ratios,
)
from accelerator_common.hitl.run_lock import WorkflowBusyError
from accelerator_common.hitl.workflow import DurableApprovalWorkflow
from accelerator_common.persistence.checkpoint_store import CosmosCheckpointStorage
from agent_framework import AgentSession, Message
from app.agents.base import SpecialistAgent
from app.maf.step_graph import run_approved_step
from auth_test_utils import bearer_headers, configure_test_auth
from durable_test_utils import actor, approval_service


class _MemoryStore:
    def __init__(self, statuses: list[StepStatus]):
        self.plan = Plan(id="plan", session_id="session", user_id="owner", initial_goal="research")
        self.steps = [
            Step(
                id=f"step-{index}", plan_id="plan", session_id="session", user_id="owner",
                action="Analyze", agent=AgentType.COMPANY, status=status,
            )
            for index, status in enumerate(statuses)
        ]
        self.plan.total_steps = len(self.steps)

    async def get_step(self, step_id, session_id):
        return next((step for step in self.steps if step.id == step_id and step.session_id == session_id), None)

    async def update_step(self, _step):
        return None

    async def get_plan(self, plan_id, session_id):
        return self.plan if (plan_id, session_id) == ("plan", "session") else None

    async def get_steps_by_plan(self, _plan_id, _session_id):
        return self.steps

    async def update_plan(self, _plan):
        return None


def _feedback(step: Step, approved: bool = True) -> HumanFeedback:
    return HumanFeedback(
        step_id="step-0", plan_id="plan", session_id="session",
        approved=approved, approval_hash=step.approval_hash,
    )


def _result(success: bool) -> ActionResponse:
    return ActionResponse(step_id="step-0", plan_id="plan", session_id="session", success=success)


def _orchestrator(store, *, require_plan=False):
    return TaskOrchestrator(
        Settings(_env_file=None, REQUIRE_PLAN_APPROVAL=require_plan),
        cosmos_store=store,
        approval_workflow=approval_service(),
    )


def test_injected_steps_reject_missing_and_unknown_tools():
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    base = {"agent": "Company_Agent", "new_task": "Read price history", "placement": "end"}
    for tool in (None, "get_historical_prices", "technical_forecast"):
        with pytest.raises(ValueError):
            injector.create_new_step({**base, "function": tool}, [], "plan", "session", "owner")
    steps, _ = injector.create_new_step(
        {**base, "function": "get_historical_stock_prices"}, [], "plan", "session", "owner"
    )
    assert steps[0].tools == ["get_historical_stock_prices"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["history", "filing", "generic_quarter", "five_years", "technical_90"])
async def test_injected_reviewed_parameters_reach_approved_provider(monkeypatch, kind):
    from contextlib import asynccontextmanager
    import pandas as pd
    from app.agents.company_agent import CompanyAgent
    from app.agents.sec_agent import SECAgent
    from app.agents.technicals_agent import TechnicalsAgent, YFUtils
    from app.services.task_injector import TaskInjector

    store = _MemoryStore([])
    store.plan.ticker = "TEST"
    orchestrator = _orchestrator(store, require_plan=True)
    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = orchestrator.available_agents
    if kind == "history":
        request = "Get three months of historical prices"
        output = (
            'ACTION: ADD_END\nNEW_TASK: Get three months of historical prices\nAGENT: Company_Agent\n'
            'FUNCTION: get_historical_stock_prices\nPARAMETERS: {"period":"3mo","interval":"1d"}'
        )
        expected_parameters = {"period": "3mo", "interval": "1d"}
    elif kind == "filing":
        request = "Analyze the Q2 2024 filing"
        output = (
            'ACTION: ADD_END\nNEW_TASK: Analyze the Q2 2024 filing\nAGENT: SEC_Agent\n'
            'FUNCTION: form_10q\nPARAMETERS: {"year":"2024","quarter":"Q2"}'
        )
        expected_parameters = {"year": "2024", "quarter": "Q2", "report_type": "10-Q"}
    elif kind == "generic_quarter":
        request = "Analyze latest 10-Q filing"
        output = (
            'ACTION: ADD_END\nNEW_TASK: Analyze latest 10-Q filing\nAGENT: SEC_Agent\n'
            'FUNCTION: sec_filings\nPARAMETERS: {"report_type":"10-Q","year":"latest"}'
        )
        expected_parameters = {"year": "latest", "report_type": "10-Q"}
    elif kind == "five_years":
        request = "Get 5-year financial metrics"
        output = (
            'ACTION: ADD_END\nNEW_TASK: Get 5-year financial metrics\nAGENT: Company_Agent\n'
            'FUNCTION: get_financial_metrics\nPARAMETERS: {"years":5}'
        )
        expected_parameters = {"years": 5}
    else:
        request = "Get 90-day technical indicators"
        output = (
            'ACTION: ADD_END\nNEW_TASK: Get 90-day technical indicators\nAGENT: Technicals_Agent\n'
            'FUNCTION: indicators\nPARAMETERS: {"days":90}'
        )
        expected_parameters = {"days": 90}
    injector._prepared = True
    injector._agent = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(text=output)))
    analysis = await injector.analyze_injection_request(request, "Research TEST", [])
    assert request in injector._agent.run.await_args.args[0][0].text
    analysis["request_text"] = request
    steps, _ = injector.create_new_step(analysis, [], "plan", "session", "owner")
    assert steps[0].parameters == expected_parameters
    store.steps = steps
    store.plan.total_steps = 1
    store.add_message = AsyncMock()
    calls = []
    if kind == "history":
        specialist = CompanyAgent()

        @asynccontextmanager
        async def fake_session(_tools):
            async def call_tool(name, arguments):
                calls.append((name, arguments))
                return SimpleNamespace(
                    content=[SimpleNamespace(text='[{"Close":10,"High":11,"Low":9},{"Close":12,"High":13,"Low":10}]')],
                    isError=False,
                )
            yield SimpleNamespace(call_tool=call_tool)

        monkeypatch.setattr(specialist, "_yahoo_session", fake_session)
        monkeypatch.setattr(specialist, "_execute_llm", AsyncMock(return_value="Synthetic analysis"))
    elif kind == "five_years":
        specialist = CompanyAgent()
        specialist.fmp_utils = SimpleNamespace(
            get_financial_metrics=lambda ticker, years: calls.append((ticker, years))
            or pd.DataFrame({"2025": {"Revenue": 123}})
        )
        monkeypatch.setattr(specialist, "_execute_llm", AsyncMock(return_value="Synthetic analysis"))
    elif kind == "technical_90":
        specialist = TechnicalsAgent()
        monkeypatch.setattr(
            YFUtils, "run_technical_analysis",
            lambda ticker, days: calls.append((ticker, days)) or {"indicators": {"available": True}},
        )
        monkeypatch.setattr(specialist, "_build_analysis_prompt_with_data", lambda *_args: "Synthetic evidence")
        monkeypatch.setattr(specialist, "_execute_llm", AsyncMock(return_value="Synthetic analysis"))
    else:
        specialist = SECAgent()

        async def fetch(ticker, year, report_type, quarter):
            calls.append((ticker, year, report_type, quarter))
            return {"filing_content": {"income": "synthetic"}, "fiscal_year": year, "period": quarter}

        monkeypatch.setattr(specialist, "_fetch_sec_data", fetch)
        monkeypatch.setattr(specialist, "_execute_llm", AsyncMock(return_value="Synthetic analysis"))
    orchestrator.registered_agents[steps[0].agent.value] = specialist
    await orchestrator.prepare_approval_gates(store.plan, steps)
    await orchestrator.handle_plan_approval(
        PlanApprovalFeedback(plan_id="plan", session_id="session", approved=True,
                             approval_hash=plan_approval_digest(store.plan, steps)),
        actor=actor(),
    )
    result = await orchestrator.handle_step_approval(
        HumanFeedback(step_id=steps[0].id, plan_id="plan", session_id="session", approved=True,
                      approval_hash=steps[0].approval_hash),
        actor=actor(),
    )
    assert result.success
    assert (await store.get_step(steps[0].id, "session")).parameters == expected_parameters
    if kind == "history":
        assert calls == [("get_historical_stock_prices", {"ticker": "TEST", "period": "3mo", "interval": "1d"})]
    elif kind == "five_years":
        assert calls == [("TEST", 5)]
    elif kind == "technical_90":
        assert calls == [("TEST", 90)]
    elif kind == "generic_quarter":
        assert calls == [("TEST", "latest", "10-Q", None)]
    else:
        assert calls == [("TEST", "2024", "10-Q", "Q2")]


def test_injection_rejects_dropped_explicit_options():
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    for analysis in (
        {"agent": "Company_Agent", "new_task": "Get history", "function": "get_historical_stock_prices",
         "request_text": "Get three months of history", "parameters": {}},
        {"agent": "Company_Agent", "new_task": "Get history", "function": "get_historical_stock_prices",
         "request_text": "Get a 3-month price history", "parameters": {}},
        {"agent": "SEC_Agent", "new_task": "Get filing", "function": "form_10q",
         "request_text": "Analyze Q2 2024", "parameters": {}},
        {"agent": "Company_Agent", "new_task": "Get history", "function": "get_historical_stock_prices",
         "request_text": "Get three months of weekly history", "parameters": {"period": "3mo"}},
        {"agent": "Company_Agent", "new_task": "Get metrics", "function": "get_financial_metrics",
         "request_text": "Get five years of metrics", "parameters": {}},
    ):
        with pytest.raises(ValueError, match="requested"):
            injector.create_new_step(analysis, [], "plan", "session", "owner")


@pytest.mark.parametrize(
    "user_request,agent,tool",
    [
        ("Analyze latest 10-Q filing", "SEC_Agent", "sec_filings"),
        ("Get 5-year financial metrics", "Company_Agent", "get_financial_metrics"),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators"),
    ],
)
def test_injection_rejects_reviewer_reproduced_substitutions(user_request, agent, tool):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: {agent}\nFUNCTION: {tool}\nPARAMETERS: {{}}"
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    with pytest.raises(ValueError, match="requested"):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


@pytest.mark.parametrize(
    "user_request,agent,tool,parameters",
    [
        ("Analyze latest annual SEC report", "SEC_Agent", "sec_filings", {"report_type": "10-Q"}),
        ("Analyze latest quarterly report", "Company_Agent", "get_company_profile", {}),
        ("Analyze latest annual financial report", "SEC_Agent", "sec_filings", {"report_type": "10-K"}),
        ("Read latest yearly report", "SEC_Agent", "form_10k", {}),
        ("What is in the latest quarterly earnings statement", "SEC_Agent", "sec_filings", {"report_type": "10-Q"}),
        ("Review latest annual SEC reports", "SEC_Agent", "sec_filings", {"report_type": "10-K"}),
        ("Analyze the SEC's latest annual disclosure", "SEC_Agent", "sec_filings", {"report_type": "10-Q"}),
        ("Show a quarterly company document", "Company_Agent", "get_company_profile", {}),
        ("Analyze Q2 report", "Company_Agent", "get_company_profile", {}),
    ],
)
def test_injection_rejects_reviewer_report_source_counterexamples(user_request, agent, tool, parameters):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = (
        f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: {agent}\n"
        f"FUNCTION: {tool}\nPARAMETERS: {json.dumps(parameters)}"
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    with pytest.raises(ValueError):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


def test_injection_rejects_model_introduced_ambiguous_report():
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = (
        'ACTION: ADD_END\nNEW_TASK: Analyze latest annual SEC report\nAGENT: SEC_Agent\n'
        'FUNCTION: sec_filings\nPARAMETERS: {"report_type":"10-Q"}'
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = "Get company profile"
    with pytest.raises(ValueError, match="report source"):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


@pytest.mark.parametrize(
    "user_request,agent,tool,parameters",
    [
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": 365}),
        ("Get 90 days of technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get 90d technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get 90min technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get .5d technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get -90-day technical indicators", "Technicals_Agent", "indicators", {"days": 90}),
        ("Get 1,090-day technical indicators", "Technicals_Agent", "indicators", {"days": 90}),
        ("Get 1_090-day technical indicators", "Technicals_Agent", "indicators", {"days": 90}),
        ("Get 90min technical indicators", "Company_Agent", "get_company_profile", {}),
        ("Get ninety-day technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get ninety sessions of technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": "90"}),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": True}),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": 0}),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": -90}),
        ("Get 90-day technical indicators", "Technicals_Agent", "indicators", {"days": 90.0}),
        ("Get 90-day technical indicators", "Company_Agent", "get_company_profile", {}),
        ("Get ninety sessions of technical indicators", "Company_Agent", "get_company_profile", {}),
        ("Review the last three months of technical indicators", "Technicals_Agent", "indicators", {}),
        ("Get 90-day technical indicators with 14-period RSI", "Technicals_Agent", "indicators", {"days": 90}),
    ],
)
def test_injection_rejects_missing_incompatible_or_ambiguous_technical_horizons(
    user_request, agent, tool, parameters
):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = (
        f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: {agent}\n"
        f"FUNCTION: {tool}\nPARAMETERS: {json.dumps(parameters)}"
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    with pytest.raises(ValueError):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


@pytest.mark.parametrize(
    "user_request",
    [
        "Get 90-day technical indicators",
        "Get 90 day technical indicators",
        "Get 90 days of technical indicators",
        "Get 90d technical indicators",
        "Get 90‐day technical indicators",
    ],
)
def test_injection_preserves_supported_technical_day_formats(user_request):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = (
        f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: Technicals_Agent\n"
        'FUNCTION: indicators\nPARAMETERS: {"days":90}'
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    steps, _ = injector.create_new_step(analysis, [], "plan", "session", "owner")
    assert steps[0].parameters == {"days": 90}


@pytest.mark.parametrize(
    "user_request,agent,tool,parameters",
    [
        ("Analyze latest 10-Q filing", "SEC_Agent", "sec_filings", {"report_type": "10-K"}),
        ("Analyze latest 10-Q filing", "SEC_Agent", "sec_filings", {"report_type": "10-Q", "year": "2024"}),
        ("Analyze latest 10-Q filing", "SEC_Agent", "form_10k", {}),
        ("Analyze latest 10-K filing", "SEC_Agent", "form_10q", {}),
        ("Use form_10q for the filing", "SEC_Agent", "sec_filings", {"report_type": "10-Q"}),
        ("Get five-year financial metrics", "Company_Agent", "get_financial_metrics", {"years": 4}),
        ("Get 5-year financial metrics", "Company_Agent", "get_company_profile", {}),
        ("Use get_financial_metrics", "Company_Agent", "get_company_profile", {}),
        ("Use get_historical_prices", "Company_Agent", "get_historical_stock_prices", {}),
        ("get_historical_prices", "Company_Agent", "get_historical_stock_prices", {}),
        ("Get 5 fiscal years of metrics", "Company_Agent", "get_financial_metrics", {}),
        ("Get 5 yrs of financial metrics", "Company_Agent", "get_financial_metrics", {}),
        ("Get eleven months of price history", "Company_Agent", "get_historical_stock_prices", {}),
        ("Get several years of financial metrics", "Company_Agent", "get_financial_metrics", {}),
        ("Get five annual periods of financial metrics", "Company_Agent", "get_financial_metrics", {}),
        ("Get 3 months of prices at 1wk interval", "Company_Agent", "get_historical_stock_prices", {"period": "3mo"}),
        ("Get 5.5-year financial metrics", "Company_Agent", "get_financial_metrics", {"years": 5}),
        ("Get -5-year financial metrics", "Company_Agent", "get_financial_metrics", {"years": 5}),
        ("Get -3-month historical prices", "Company_Agent", "get_historical_stock_prices", {"period": "3mo"}),
        ("Get 2024 financial metrics", "Company_Agent", "get_financial_metrics", {}),
        ("Analyze the latest quarterly filing", "SEC_Agent", "sec_filings", {}),
        ("Analyze the latest quarterly report", "SEC_Agent", "sec_filings", {}),
        ("Analyze the 10-Q from five quarters ago", "SEC_Agent", "sec_filings", {"report_type": "10-Q"}),
        ("Get 5-year financial metrics", "Fundamentals_Agent", "financial_ratios", {}),
        ("Compare 4-year and 5-year financial metrics", "Company_Agent", "get_financial_metrics", {"years": 5}),
    ],
)
def test_injection_rejects_conflicting_form_horizon_or_named_tool(user_request, agent, tool, parameters):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    response = (
        f"ACTION: ADD_END\nNEW_TASK: {user_request}\nAGENT: {agent}\n"
        f"FUNCTION: {tool}\nPARAMETERS: {json.dumps(parameters)}"
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    with pytest.raises(ValueError):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


def test_nonparameterized_injection_still_works():
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    analysis = injector._parse_analysis(
        'ACTION: ADD_END\nNEW_TASK: Get company profile\nAGENT: Company_Agent\n'
        'FUNCTION: get_company_profile\nPARAMETERS: {}',
        [],
    )
    analysis["request_text"] = "Get company profile"
    steps, _ = injector.create_new_step(analysis, [], "plan", "session", "owner")
    assert steps[0].tools == ["get_company_profile"] and steps[0].parameters == {}
    filing = injector._parse_analysis(
        'ACTION: ADD_END\nNEW_TASK: Analyze SEC filing\nAGENT: SEC_Agent\n'
        'FUNCTION: sec_filings\nPARAMETERS: {}',
        [],
    )
    filing["request_text"] = "Analyze SEC filing"
    steps, _ = injector.create_new_step(filing, [], "plan", "session", "owner")
    assert steps[0].parameters == {"year": "latest", "report_type": "10-K"}
    report = injector._parse_analysis(
        'ACTION: ADD_END\nNEW_TASK: Generate annual report\nAGENT: Report_Agent\n'
        'FUNCTION: document_generation\nPARAMETERS: {}',
        [],
    )
    report["request_text"] = "Generate annual report"
    steps, _ = injector.create_new_step(report, [], "plan", "session", "owner")
    assert steps[0].tools == ["document_generation"]
    technical = injector._parse_analysis(
        'ACTION: ADD_END\nNEW_TASK: Get technical indicators\nAGENT: Technicals_Agent\n'
        'FUNCTION: indicators\nPARAMETERS: {}',
        [],
    )
    technical["request_text"] = "Get technical indicators"
    steps, _ = injector.create_new_step(technical, [], "plan", "session", "owner")
    assert steps[0].tools == ["indicators"] and steps[0].parameters == {}
    explicit = injector._parse_analysis(
        'ACTION: ADD_END\nNEW_TASK: Analyze 10-K annual SEC report\nAGENT: SEC_Agent\n'
        'FUNCTION: sec_filings\nPARAMETERS: {"report_type":"10-K"}',
        [],
    )
    explicit["request_text"] = "Analyze 10-K annual SEC report"
    steps, _ = injector.create_new_step(explicit, [], "plan", "session", "owner")
    assert steps[0].parameters == {"year": "latest", "report_type": "10-K"}


@pytest.mark.parametrize(
    "user_request,model_action,tool,parameters",
    [
        ("Analyze the latest 10-Q filing", "Analyze the latest 10-K filing", "sec_filings", {"report_type": "10-Q"}),
        ("Analyze Q2 2024", "Analyze Q3 2024", "form_10q", {"year": "2024", "quarter": "Q2"}),
        ("Analyze Q2 2024", "Analyze the latest Q2 filing", "form_10q", {"year": "2024", "quarter": "Q2"}),
        ("Get 5-year metrics", "Get 4-year metrics", "get_financial_metrics", {"years": 5}),
    ],
)
def test_injection_rejects_model_action_that_contradicts_original_request(
    user_request, model_action, tool, parameters
):
    from app.services.task_injector import TaskInjector

    injector = TaskInjector.__new__(TaskInjector)
    injector.agent_capabilities = _orchestrator(_MemoryStore([])).available_agents
    agent = "SEC_Agent" if tool in {"sec_filings", "form_10q"} else "Company_Agent"
    response = (
        f"ACTION: ADD_END\nNEW_TASK: {model_action}\nAGENT: {agent}\n"
        f"FUNCTION: {tool}\nPARAMETERS: {json.dumps(parameters)}"
    )
    analysis = injector._parse_analysis(response, [])
    analysis["request_text"] = user_request
    with pytest.raises(ValueError):
        injector.create_new_step(analysis, [], "plan", "session", "owner")


@pytest.mark.asyncio
async def test_approval_executor_roundtrips_native_session_state():
    from accelerator_common.hitl.workflow import _ApprovalExecutor

    service = approval_service()
    storage = service.checkpoint_storage("run", "gate", "session")
    storage.agent_session.service_session_id = "provider-session-123"
    storage.agent_session.state["turn_count"] = 2
    original = _ApprovalExecutor(service.audit, storage)
    payload = await original.on_checkpoint_save()

    restored_storage = service.checkpoint_storage("run", "gate", "session")
    restored = _ApprovalExecutor(service.audit, restored_storage)
    await restored.on_checkpoint_restore(payload)
    assert restored.agent_session.session_id == "session"
    assert restored.agent_session.service_session_id == "provider-session-123"
    assert restored.agent_session.state["turn_count"] == 2


@pytest.mark.asyncio
async def test_native_session_rejects_credential_state():
    from accelerator_common.hitl.workflow import _ApprovalExecutor

    service = approval_service()
    storage = service.checkpoint_storage("run", "gate", "session")
    executor = _ApprovalExecutor(service.audit, storage)
    for state in (
        {"access_token": "synthetic-token"},
        {"provider": {"assertion": "synthetic-token"}},
        {"history": [{"text": "Bearer synthetic-credential"}]},
        {"history": [{"text": "eyJsyntheticHeader.syntheticPayload.syntheticSignature-"}]},
    ):
        executor.agent_session.state = state
        with pytest.raises(ValueError, match="credential"):
            await executor.on_checkpoint_save()


@pytest.mark.asyncio
async def test_native_session_state_survives_real_checkpoint_resume():
    service = approval_service()
    initial = service.checkpoint_storage("run", "gate", "session")
    initial.agent_session.service_session_id = "provider-session-123"
    initial.agent_session.state["turn_count"] = 2
    binding = service._binding(
        run_id="run", session_id="session", kind="step_approval",
        target="step", payload_sha256="a" * 64,
    )
    paused = await service._workflow(initial).run(service._request(binding))
    assert len(paused.get_request_info_events()) == 1
    checkpoint = await initial.get_resumable(workflow_name="finagent-approval-v1")
    assert checkpoint is not None
    resumed = service.checkpoint_storage("run", "gate", "session")
    await resumed.claim_resume(checkpoint.checkpoint_id)
    await service._workflow(resumed, checkpoint.checkpoint_id, actor()).run(
        checkpoint_id=checkpoint.checkpoint_id,
        responses={"decision": {"checkpoint_id": checkpoint.checkpoint_id, "approved": True}},
    )
    assert resumed.agent_session.service_session_id == "provider-session-123"
    assert resumed.agent_session.state["turn_count"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("service_id", ["provider-session-123", {"provider": "azure", "id": "thread_123"}])
async def test_native_textual_provider_state_survives_real_checkpoint_resume(service_id):
    service = approval_service()
    initial = service.checkpoint_storage("run", "text-gate", "session")
    initial.agent_session.service_session_id = service_id
    initial.agent_session.state["provider"] = {
        "cursor": "page-2",
        "history": [Message("assistant", ["The company supplies cloud software."])],
    }
    binding = service._binding(
        run_id="run", session_id="session", kind="step_approval",
        target="step", payload_sha256="b" * 64,
    )
    paused = await service._workflow(initial).run(service._request(binding))
    assert len(paused.get_request_info_events()) == 1
    checkpoint = await initial.get_resumable(workflow_name="finagent-approval-v1")
    assert checkpoint is not None
    resumed = service.checkpoint_storage("run", "text-gate", "session")
    await resumed.claim_resume(checkpoint.checkpoint_id)
    await service._workflow(resumed, checkpoint.checkpoint_id, actor()).run(
        checkpoint_id=checkpoint.checkpoint_id,
        responses={"decision": {"checkpoint_id": checkpoint.checkpoint_id, "approved": True}},
    )
    assert resumed.agent_session.service_session_id == service_id
    assert resumed.agent_session.state["provider"]["cursor"] == "page-2"
    assert isinstance(resumed.agent_session.state["provider"]["history"][0], Message)
    assert resumed.agent_session.state["provider"]["history"][0].text == "The company supplies cloud software."


@pytest.mark.asyncio
async def test_iq_retrieval_cannot_enter_checkpointed_specialist_session():
    service = approval_service()
    storage = service.checkpoint_storage("run", "step", "session")
    specialist = SimpleNamespace(process=AsyncMock())
    with pytest.raises(ValueError, match="outside checkpointed"):
        await run_approved_step(
            specialist, "Research", {"planned_tools": ["iq_web_news"]},
            session_id="session", storage=storage,
        )
    specialist.process.assert_not_awaited()


@pytest.mark.asyncio
async def test_assertion_in_specialist_context_fails_before_checkpoint(monkeypatch):
    from app.services import task_orchestrator as orchestrator_module

    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.tools = ["get_company_profile"]
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(store)
    orchestrator.registered_agents[AgentType.COMPANY.value] = SimpleNamespace(process=AsyncMock())
    monkeypatch.setattr(
        orchestrator, "_build_task_and_context_from_step",
        AsyncMock(return_value=("Research", {"provider": {"text": "synthetic-assertion-canary"}})),
    )
    run = AsyncMock()
    monkeypatch.setattr(orchestrator_module, "run_approved_step", run)
    response = await orchestrator._execute_step(step, _feedback(step), assertion="synthetic-assertion-canary")
    assert not response.success
    run.assert_not_awaited()
    assert "synthetic-assertion-canary" not in repr(store.add_message.call_args_list)


@pytest.mark.asyncio
async def test_result_write_followed_by_step_commit_failure_is_failed(monkeypatch):
    from app.services import task_orchestrator as orchestrator_module

    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.tools = ["get_company_profile"]
    messages = []
    store.add_message = AsyncMock(side_effect=lambda message: messages.append(message.model_copy(deep=True)))

    async def update(current):
        if current.status == StepStatus.COMPLETED:
            raise RuntimeError("synthetic commit failure")

    store.update_step = update
    orchestrator = _orchestrator(store)
    orchestrator.registered_agents[AgentType.COMPANY.value] = SimpleNamespace(process=AsyncMock())
    monkeypatch.setattr(orchestrator_module, "run_approved_step", AsyncMock(return_value="synthetic result"))
    result = await orchestrator._execute_step(step, _feedback(step))

    assert not result.success
    assert step.status == StepStatus.FAILED
    assert step.result_message_id is None and step.agent_reply is None
    assert [message.message_type for message in messages] == ["progress", "action_response", "error"]


@pytest.mark.parametrize(
    "tool,parameters",
    [
        ("form_10q", {"report_type": "10-K"}),
        ("form_10k", {"quarter": "Q2"}),
        ("form_10q", {"quarter": "Q4"}),
        ("form_10q", {"year": "twenty"}),
        ("get_financial_metrics", {"years": 0}),
        ("get_historical_stock_prices", {"period": "2y", "interval": "1m"}),
        ("get_recommendations", {"recommendation_type": "unknown"}),
    ],
)
def test_invalid_reviewed_provider_parameters_are_rejected_before_publication(tool, parameters):
    orchestrator = _orchestrator(_MemoryStore([]))
    agent = "SEC_Agent" if tool.startswith("form_") else "Company_Agent"
    with pytest.raises(PlanParsingError):
        orchestrator._validate_plan_steps([PlanStep(1, "Fetch", agent, tool, parameters)])


def test_planner_preserves_reviewed_company_parameters():
    orchestrator = _orchestrator(_MemoryStore([]))
    reviewed = [
        PlanStep(1, "Fetch history", "Company_Agent", "get_historical_stock_prices", {"period": "2y", "interval": "1wk"}),
        PlanStep(2, "Fetch metrics", "Company_Agent", "get_financial_metrics", {"years": 5}),
        PlanStep(3, "Fetch upgrades", "Company_Agent", "get_recommendations", {"recommendation_type": "upgrades_downgrades"}),
    ]
    _, steps = orchestrator._convert_plan_steps_to_models(
        reviewed, input_task=InputTask(description="Fetch data"), session_id="session", user_id="owner", ticker="TEST"
    )
    assert [step.parameters for step in steps] == [item.parameters for item in reviewed]


@pytest.mark.asyncio
async def test_unquoted_numeric_plan_parameters_reach_provider_as_integers(monkeypatch):
    import pandas as pd
    from app.agents.company_agent import CompanyAgent
    from app.agents.technicals_agent import TechnicalsAgent, YFUtils
    from app.maf.planning import MAFDynamicPlanner

    text = (
        "Step 1: Fetch metrics. Agent: Company_Agent. Tool: get_financial_metrics. Parameters: {years: 5}.\n"
        "Step 2: Analyze indicators. Agent: Technicals_Agent. Tool: indicators. Parameters: {days: 90}."
    )
    parsed = MAFDynamicPlanner.parse_plan_text(
        text, objective="Research TEST", files_info=[], summary_type="executive", persona="investment", ticker="TEST"
    )
    store = _MemoryStore([])
    store.plan.ticker = "TEST"
    orchestrator = _orchestrator(store)
    _, steps = orchestrator._convert_plan_steps_to_models(
        parsed, input_task=InputTask(description="Research TEST"),
        session_id="session", user_id="owner", ticker="TEST", plan_id="plan",
    )
    calls = []
    company = CompanyAgent()
    company.fmp_utils = SimpleNamespace(
        get_financial_metrics=lambda ticker, years: calls.append(("metrics", ticker, years))
        or pd.DataFrame({"2025": {"Revenue": 123}})
    )
    monkeypatch.setattr(
        YFUtils, "run_technical_analysis",
        lambda ticker, days: calls.append(("technicals", ticker, days)) or {"indicators": {"available": True}},
    )
    for step in steps:
        feedback = HumanFeedback(step_id=step.id, plan_id="plan", session_id="session", approved=True)
        task, context = await orchestrator._build_task_and_context_from_step(step, feedback)
        context["planned_tools"] = step.tools
        if step.agent == AgentType.COMPANY:
            await company._fetch_data_for_task("TEST", task, context)
        else:
            await TechnicalsAgent()._fetch_technical_data("TEST", context["days"])
    assert calls == [("metrics", "TEST", 5), ("technicals", "TEST", 90)]


@pytest.mark.parametrize("value", ['"90"', "0", "True"])
def test_invalid_parsed_technical_horizons_are_rejected(value):
    from app.maf.planning import MAFDynamicPlanner

    text = f"Step 1: Analyze. Agent: Technicals_Agent. Tool: indicators. Parameters: {{days: {value}}}."
    parsed = MAFDynamicPlanner.parse_plan_text(
        text, objective="Research TEST", files_info=[], summary_type="executive", persona="investment", ticker="TEST"
    )
    with pytest.raises(PlanParsingError, match="positive integer days"):
        _orchestrator(_MemoryStore([]))._validate_plan_steps(parsed)


@pytest.mark.asyncio
async def test_app_selects_file_payloads_only_with_explicit_local_opt_in(monkeypatch):
    from durable_test_utils import DurableStoreDouble

    monkeypatch.setenv("ACCEL_PROFILE", "local")
    monkeypatch.setenv("OBS_ENVIRONMENT", "local")
    monkeypatch.setenv("FINAGENT_CHECKPOINT_STORAGE", "file")
    cosmos = SimpleNamespace(
        initialize=AsyncMock(), close=AsyncMock(), _store=DurableStoreDouble()
    )
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=cosmos)
    orchestrator.agent_factory = SimpleNamespace(prepare=AsyncMock(), close=AsyncMock())
    orchestrator.planning_agent = object()
    monkeypatch.setattr(orchestrator, "_register_agents", lambda: None)
    await orchestrator.initialize()
    assert orchestrator.approval_workflow.checkpoint_backend == "file"
    await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_app_rejects_file_checkpoint_mode_outside_local_profile(monkeypatch):
    from durable_test_utils import DurableStoreDouble

    monkeypatch.setenv("ACCEL_PROFILE", "production")
    monkeypatch.setenv("FINAGENT_CHECKPOINT_STORAGE", "file")
    cosmos = SimpleNamespace(
        initialize=AsyncMock(), close=AsyncMock(), _store=DurableStoreDouble()
    )
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=cosmos)
    orchestrator.agent_factory = SimpleNamespace(prepare=AsyncMock(), close=AsyncMock())
    with pytest.raises(ValueError, match="ACCEL_PROFILE=local"):
        await orchestrator.initialize()
    orchestrator.agent_factory.prepare.assert_not_awaited()
    await orchestrator.shutdown()


@pytest.mark.asyncio
async def test_failed_execution_is_not_overwritten_as_completed(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store)
    await orchestrator.prepare_approval_gates(store.plan, store.steps)

    async def fail(step, _feedback, **_kwargs):
        step.status = StepStatus.FAILED
        return _result(False)

    monkeypatch.setattr(orchestrator, "_execute_step", fail)
    result = await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())

    assert result.success is False
    assert store.steps[0].status == StepStatus.FAILED
    assert store.plan.overall_status == PlanStatus.FAILED
    assert store.plan.failed_steps == 1


@pytest.mark.asyncio
async def test_unmet_dependency_does_not_complete_or_fail_pending_step(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store)
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    monkeypatch.setattr(orchestrator, "_execute_step", AsyncMock(return_value=_result(False)))

    assert not (await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())).success
    assert store.steps[0].status == StepStatus.PLANNED
    assert store.plan.overall_status == PlanStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_completed_dependency_without_output_does_not_become_synthetic_evidence():
    store = _MemoryStore([StepStatus.COMPLETED, StepStatus.PLANNED])
    store.steps[1].dependencies = [store.steps[0].id]
    store.get_messages = AsyncMock(return_value=[])
    orchestrator = _orchestrator(store)
    with pytest.raises(DataUnavailableError):
        await orchestrator._get_dependency_artifacts(store.steps[1])


@pytest.mark.asyncio
async def test_completed_dependency_with_output_is_available_to_later_step():
    store = _MemoryStore([StepStatus.COMPLETED, StepStatus.PLANNED])
    store.steps[0].agent_reply = "synthetic dependency output"
    store.steps[1].dependencies = [store.steps[0].id]
    store.get_messages = AsyncMock(return_value=[])
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=store)
    assert (await orchestrator._check_dependencies(store.steps[1]))[0]
    result = await orchestrator._get_dependency_artifacts(store.steps[1])
    assert result["dependency_artifacts"][0]["content"] == "synthetic dependency output"


@pytest.mark.asyncio
async def test_rejected_dependency_is_skipped_when_user_proceeds():
    store = _MemoryStore([StepStatus.REJECTED, StepStatus.PLANNED])
    store.steps[1].dependencies = [store.steps[0].id]
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=store)
    assert (await orchestrator._check_dependencies(store.steps[1]))[0]
    assert (await orchestrator._get_dependency_artifacts(store.steps[1])) == {"dependency_artifacts": []}


def test_required_artifacts_must_be_present_with_content():
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.required_artifacts = ["get_yahoo_finance_news"]
    with pytest.raises(DataUnavailableError):
        TaskOrchestrator._validate_required_artifacts(
            step, {"dependency_artifacts": [{"tools": ["get_yahoo_finance_news"], "content": ""}]}
        )
    TaskOrchestrator._validate_required_artifacts(
        step, {"dependency_artifacts": [{"tools": ["get_yahoo_finance_news"], "content": "synthetic source"}]}
    )


@pytest.mark.asyncio
async def test_mixed_success_and_failure_is_not_a_completed_plan():
    store = _MemoryStore([StepStatus.COMPLETED, StepStatus.FAILED])
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=store)
    await orchestrator._update_plan_status_if_complete("plan", "session")
    assert store.plan.overall_status == PlanStatus.FAILED


@pytest.mark.asyncio
async def test_plan_status_write_failure_is_not_reported_as_success(monkeypatch):
    store = _MemoryStore([StepStatus.COMPLETED])
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=store)
    monkeypatch.setattr(store, "update_plan", AsyncMock(side_effect=RuntimeError("storage unavailable")))
    with pytest.raises(RuntimeError, match="storage unavailable"):
        await orchestrator._update_plan_status_if_complete("plan", "session")


@pytest.mark.asyncio
async def test_partial_plan_cannot_be_approved_or_marked_complete():
    store = _MemoryStore([StepStatus.PLANNED])
    store.plan.total_steps = 2
    orchestrator = _orchestrator(store)
    with pytest.raises(PlanIntegrityError):
        await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())
    with pytest.raises(PlanIntegrityError):
        await orchestrator._update_plan_status_if_complete("plan", "session")
    assert store.plan.overall_status == PlanStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_plan_is_not_published_if_a_step_write_fails(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED, StepStatus.PLANNED])
    calls = []

    async def add_step(step):
        calls.append(step.id)
        if len(calls) == 2:
            raise RuntimeError("write failed")

    store.add_step = add_step
    store.add_plan = AsyncMock()
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=store)
    with pytest.raises(RuntimeError, match="write failed"):
        await orchestrator._persist_new_plan(store.plan, store.steps)
    store.add_plan.assert_not_awaited()


@pytest.mark.asyncio
async def test_planner_checkpoint_pointer_failure_does_not_publish_plan(monkeypatch):
    from app.services import task_orchestrator

    class Planner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def generate_plan(self, **_kwargs):
            return [PlanStep(1, "Get company profile", "Company_Agent", "get_company_profile")]

    store = _MemoryStore([])
    store.create_session = AsyncMock()
    store.add_step = AsyncMock()
    store.add_plan = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    orchestrator.planning_agent = object()
    orchestrator.approval_workflow.store.fail_plan_pointer = True
    monkeypatch.setattr(task_orchestrator, "MAFDynamicPlanner", Planner)
    with pytest.raises(RuntimeError, match="plan pointer failure"):
        await orchestrator.create_plan_from_objective(
            InputTask(description="Get company profile", ticker="TEST", user_id="owner")
        )
    store.add_step.assert_awaited_once()
    store.add_plan.assert_not_awaited()


@pytest.mark.parametrize(
    "objective,expected",
    [
        ("Get the company profile, recent financial ratios, and a report", True),
        ("Get the company profile and report; do not fetch financial ratios", False),
        ("No financial ratios; provide a company report", False),
        ("Do not fetch news, but analyze financial ratios", True),
        ("Analyze not only financial ratios but also the company profile", True),
    ],
)
def test_financial_ratio_coverage_respects_explicit_negation(objective, expected):
    assert _requests_financial_ratios(objective) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("revised_has_ratios", [True, False])
async def test_planner_retries_missing_requested_ratios_before_publication(monkeypatch, revised_has_ratios):
    from app.services import task_orchestrator

    company = PlanStep(1, "Get company profile", "Company_Agent", "get_company_profile")
    ratios = PlanStep(2, "Analyze financial ratios", "Fundamentals_Agent", "financial_ratios")
    report = PlanStep(3, "Write report", "Report_Agent", "document_generation")
    rules_seen = []

    class Planner:
        def __init__(self, _agent, *, planning_rules):
            rules_seen.append(planning_rules)

        async def generate_plan(self, **_kwargs):
            if len(rules_seen) == 1 or not revised_has_ratios:
                return [company, report]
            return [company, ratios, report]

    store = _MemoryStore([])
    store.create_session = AsyncMock()
    store.add_step = AsyncMock()
    store.add_plan = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    orchestrator.planning_agent = object()
    monkeypatch.setattr(task_orchestrator, "MAFDynamicPlanner", Planner)
    objective = "Get the company profile, recent financial ratios, then synthesize a report"
    assert "ONLY 1-2" not in orchestrator._compose_planning_rules(objective)
    if revised_has_ratios:
        result = await orchestrator.create_plan_from_objective(
            InputTask(description=objective, ticker="TEST", user_id="owner")
        )
        assert [step.tools[0] for step in result.steps] == [
            "get_company_profile", "financial_ratios", "document_generation"
        ]
        assert store.add_step.await_count == 3
        store.add_plan.assert_awaited_once()
    else:
        with pytest.raises(PlanCoverageError, match="omitted explicitly requested financial ratios"):
            await orchestrator.create_plan_from_objective(
                InputTask(description=objective, ticker="TEST", user_id="owner")
            )
        store.add_step.assert_not_awaited()
        store.add_plan.assert_not_awaited()
    assert len(rules_seen) == 2 and "previous draft omitted" in rules_seen[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_tool,should_succeed", [
    ("iq_web_news", True),
    ("unknown_unreviewed_tool", False),
])
async def test_planner_repairs_unparseable_draft_without_publishing_unknown_tools(
    monkeypatch, second_tool, should_succeed
):
    from app.services import task_orchestrator

    rules_seen = []

    class Planner:
        def __init__(self, _agent, *, planning_rules):
            rules_seen.append(planning_rules)

        async def generate_plan(self, **_kwargs):
            if len(rules_seen) == 1:
                raise PlanParsingError("Planner returned unexpected text; refusing a partial plan")
            return [PlanStep(1, "Retrieve news", "Company_Agent", second_tool)]

    store = _MemoryStore([])
    store.create_session = AsyncMock()
    store.add_step = AsyncMock()
    store.add_plan = AsyncMock()
    monkeypatch.setenv("IQ_WEB_ENABLED", "true")
    orchestrator = _orchestrator(store, require_plan=True)
    orchestrator.planning_agent = object()
    monkeypatch.setattr(task_orchestrator, "MAFDynamicPlanner", Planner)
    task = InputTask(description="Research MSFT news with Web IQ", ticker="MSFT", user_id="owner")
    if should_succeed:
        result = await orchestrator.create_plan_from_objective(task)
        assert result.steps[0].tools == ["iq_web_news"]
        store.add_plan.assert_awaited_once()
    else:
        with pytest.raises(PlanParsingError, match="unsupported tool"):
            await orchestrator.create_plan_from_objective(task)
        store.add_step.assert_not_awaited()
        store.add_plan.assert_not_awaited()
    assert len(rules_seen) == 2 and "previous draft" in rules_seen[1].lower()


@pytest.mark.asyncio
async def test_rejection_is_a_successful_decision_and_all_rejected_is_cancelled():
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store)
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    result = await orchestrator.handle_step_approval(_feedback(store.steps[0], False), actor=actor())
    assert result.success is True
    assert store.steps[0].status == StepStatus.REJECTED
    assert store.steps[0].human_approval_status == HumanFeedbackStatus.REJECTED
    assert store.plan.overall_status == PlanStatus.CANCELLED


@pytest.mark.asyncio
async def test_concurrent_duplicate_approvals_execute_once_in_one_process(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store)
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    calls = 0

    async def execute(step, _feedback, **_kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        step.status = StepStatus.COMPLETED
        return _result(True)

    monkeypatch.setattr(orchestrator, "_execute_step", execute)
    results = await asyncio.gather(
        orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor()),
        orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor()),
        return_exceptions=True,
    )
    assert calls == 1
    assert sum(isinstance(result, StepAlreadyDecidedError) for result in results) == 1
    assert store.plan.overall_status == PlanStatus.COMPLETED


@pytest.mark.asyncio
async def test_changed_step_is_not_executed_using_an_old_approval(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store)
    reviewed = _feedback(store.steps[0])
    store.steps[0].action = "Changed after review"
    execute = AsyncMock()
    monkeypatch.setattr(orchestrator, "_execute_step", execute)
    with pytest.raises(ApprovalMismatchError):
        await orchestrator.handle_step_approval(reviewed, actor=actor())
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_planner_period_parameters_reach_the_specialist_context():
    store = _MemoryStore([])
    orchestrator = _orchestrator(store)
    plan, steps = orchestrator._convert_plan_steps_to_models(
        [PlanStep(1, "Review filing", "SEC_Agent", "sec_filings", {"year": "2024", "report_type": "10-Q"})],
        input_task=InputTask(description="research"), session_id="session", user_id="owner", ticker="TEST",
    )
    store.plan = plan
    _, context = await orchestrator._build_task_and_context_from_step(
        steps[0], HumanFeedback(plan_id=plan.id, session_id="session", approved=True)
    )
    assert context["year"] == "2024"
    assert context["report_type"] == "10-Q"


@pytest.mark.parametrize(
    "steps",
    [
        [PlanStep(1, "Get data", "Unknown_Agent", "get_company_profile")],
        [PlanStep(1, "Get data", "Company_Agent", "unknown_tool")],
        [
            PlanStep(1, "Get data", "Company_Agent", "get_company_profile"),
            PlanStep(1, "Get data", "Company_Agent", "get_company_profile"),
        ],
        [PlanStep(1, "Get data", "Company_Agent", "get_company_profile", {"dependencies": [9]})],
        [PlanStep(1, "Get data", "Company_Agent", "get_company_profile", {"dependencies": ["invalid"]})],
        [
            PlanStep(1, "Get data", "Company_Agent", "get_company_profile", {"dependencies": [2]}),
            PlanStep(2, "Get data", "Company_Agent", "get_company_profile"),
        ],
    ],
)
def test_invalid_plans_are_rejected_instead_of_silently_dropping_dependencies(steps):
    orchestrator = TaskOrchestrator(Settings(_env_file=None), cosmos_store=_MemoryStore([]))
    with pytest.raises(PlanParsingError):
        orchestrator._convert_plan_steps_to_models(
            steps, input_task=InputTask(description="research"), session_id="session", user_id="owner", ticker="TEST"
        )


def test_authenticated_route_workflow_with_unit_test_doubles(monkeypatch):
    from app.services import task_orchestrator

    class Store:
        def __init__(self):
            self.session = None
            self.plan = None
            self.steps = {}
            self.messages = []

        async def create_session(self, session):
            self.session = session

        async def add_plan(self, plan):
            self.plan = plan

        async def add_step(self, step):
            self.steps[step.id] = step

        async def get_plan(self, plan_id, session_id=None):
            return self.plan if self.plan and self.plan.id == plan_id else None

        async def get_step(self, step_id, _session_id):
            return self.steps.get(step_id)

        async def get_steps_by_plan(self, plan_id, _session_id=None):
            return [step for step in self.steps.values() if step.plan_id == plan_id]

        async def update_step(self, _step):
            return None

        async def update_plan(self, _plan):
            return None

        async def add_message(self, message):
            self.messages.append(message)

        async def get_messages_by_plan(self, plan_id):
            return [message for message in self.messages if message.plan_id == plan_id]

    class Planner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def generate_plan(self, **_kwargs):
            return [PlanStep(1, "Get company profile", "Company_Agent", "get_company_profile")]

    seen_context = []

    class Specialist:
        async def process(self, _task, context, session_id):
            seen_context.append((context, session_id))
            return "Synthetic unit-test result"

    configure_test_auth(monkeypatch)
    monkeypatch.setattr(task_orchestrator, "MAFDynamicPlanner", Planner)
    store = Store()
    orchestrator = _orchestrator(store, require_plan=True)
    orchestrator.planning_agent = object()
    orchestrator.registered_agents[AgentType.COMPANY.value] = Specialist()
    monkeypatch.setattr(orchestrator, "_extract_ticker_from_text", AsyncMock(return_value="TEST"))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_task_orchestrator] = lambda: orchestrator
    client = TestClient(app)
    owner = bearer_headers("owner")

    created = client.post("/api/input_task", json={"description": "Get company profile", "ticker": "TEST"}, headers=owner)
    assert created.status_code == 200
    orchestrator._extract_ticker_from_text.assert_not_awaited()
    plan = created.json()
    step_id = plan["steps"][0]["id"]
    feedback = {
        "step_id": step_id, "plan_id": plan["id"], "session_id": plan["session_id"], "approved": True,
        "approval_hash": plan["steps"][0]["approval_hash"],
    }
    assert client.post("/api/approve_step", json=feedback, headers=bearer_headers("other")).status_code == 403
    plan_feedback = {
        "plan_id": plan["id"], "session_id": plan["session_id"], "approved": True,
        "approval_hash": plan["plan_approval_hash"],
    }
    assert client.post("/api/approve_plan", json=plan_feedback, headers=bearer_headers("other")).status_code == 403
    assert client.post(
        "/api/approve_plan", json={**plan_feedback, "approval_hash": "0" * 64}, headers=owner
    ).status_code == 409
    assert client.post("/api/approve_plan", json=plan_feedback, headers=owner).status_code == 200
    recovery_path = f"/api/plans/{plan['session_id']}/{plan['id']}/recovery"
    assert client.get(recovery_path).status_code == 401
    assert client.get(recovery_path, headers=bearer_headers("other")).status_code == 403
    assert client.get(recovery_path, headers=owner).json()["state"] == "no_recovery_issue"
    assert client.post(
        "/api/approve_step", json={**feedback, "approval_hash": "0" * 64}, headers=owner
    ).status_code == 409
    assert client.post(
        "/api/approve_step", json={**feedback, "updated_action": "Unreviewed change"}, headers=owner
    ).status_code == 409
    assert not seen_context
    approved = client.post("/api/approve_step", json=feedback, headers=owner)
    assert approved.status_code == 200 and approved.json()["success"] is True
    assert seen_context[0][0]["planned_tools"] == ["get_company_profile"]
    assert any(
        item.get("kind") == "checkpoint_manifest" and item.get("workflow_name") == "finagent-approved-step-v1"
        for item in orchestrator.approval_workflow.store.items.values()
    )
    assert client.post("/api/approve_step", json=feedback, headers=owner).status_code == 409
    persisted = client.get(f"/api/plans/{plan['session_id']}/{plan['id']}", headers=owner).json()
    assert persisted["overall_status"] == "completed"
    assert persisted["steps"][0]["status"] == "completed"
    assert persisted["steps"][0]["human_approval_status"] == "accepted"
    assert persisted["steps_requiring_approval"] == 0
    messages = client.get(f"/api/messages/{plan['session_id']}?plan_id={plan['id']}", headers=owner).json()
    assert any(message["message_type"] == "action_response" for message in messages)


async def _approve_plan_for_test(orchestrator, store):
    await orchestrator.prepare_approval_gates(store.plan, store.steps)
    return await orchestrator.handle_plan_approval(
        PlanApprovalFeedback(
            plan_id=store.plan.id, session_id=store.plan.session_id, approved=True,
            approval_hash=plan_approval_digest(store.plan, store.steps),
        ),
        actor=actor(),
    )


@pytest.mark.asyncio
async def test_two_orchestrators_cannot_execute_the_same_approved_step(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    first = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(first, store)
    second = TaskOrchestrator(
        first.settings,
        cosmos_store=store,
        approval_workflow=DurableApprovalWorkflow(first.approval_workflow.store),
    )
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def execute(step, _feedback, **_kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        await finish.wait()
        step.status = StepStatus.COMPLETED
        return _result(True)

    monkeypatch.setattr(first, "_execute_step", execute)
    monkeypatch.setattr(second, "_execute_step", execute)
    running = asyncio.create_task(first.handle_step_approval(_feedback(store.steps[0]), actor=actor()))
    await entered.wait()
    with pytest.raises(WorkflowBusyError):
        await second.handle_step_approval(_feedback(store.steps[0]), actor=actor())
    finish.set()
    assert (await running).success
    assert calls == 1
    step_record = await first.approval_workflow.get_record(
        run_id="plan", session_id="session", kind="step_approval",
        target="step-0", payload_sha256=store.steps[0].approval_hash,
    )
    assert step_record is not None and step_record.approver_oid == "owner"


@pytest.mark.asyncio
async def test_failed_audit_blocks_execution_and_retains_uncertain_lock(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    execute = AsyncMock()
    monkeypatch.setattr(orchestrator, "_execute_step", execute)
    orchestrator.approval_workflow.store.fail_audit = True
    with pytest.raises(Exception):
        await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())
    execute.assert_not_awaited()
    assert store.steps[0].status == StepStatus.PLANNED
    with pytest.raises(WorkflowBusyError):
        async with orchestrator.lock_plan("plan"):
            pass


@pytest.mark.asyncio
async def test_changed_plan_or_unreviewed_feedback_cannot_execute(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    execute = AsyncMock()
    monkeypatch.setattr(orchestrator, "_execute_step", execute)
    store.steps[0].action = "Changed after plan approval"
    with pytest.raises(ApprovalMismatchError, match="approve the current plan"):
        await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())
    await _approve_plan_for_test(orchestrator, store)
    feedback = _feedback(store.steps[0])
    feedback.human_feedback = "Unreviewed instructions"
    with pytest.raises(ApprovalMismatchError, match="review feedback"):
        await orchestrator.handle_step_approval(feedback, actor=actor())
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_inspection_reports_audited_uncertain_execution_without_unlocking():
    store = _MemoryStore([StepStatus.PLANNED])
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    digest = store.steps[0].approval_hash
    await orchestrator.approval_workflow.decide(
        run_id="plan", session_id="session", kind="step_approval", target="step-0",
        payload_sha256=digest, approved=True, actor=actor(),
    )
    lease = orchestrator.lock_plan("plan")
    await lease.__aenter__()
    await lease.begin("step_approval", session_id="session", target_id="step-0", payload_sha256=digest)
    await lease.advance("executing")
    store.steps[0].status = StepStatus.EXECUTING

    snapshot = await routes.inspect_plan_recovery("session", "plan", "owner", orchestrator)
    assert snapshot["state"] == "active_or_interrupted"
    assert snapshot["phase"] == "executing"
    assert snapshot["approval"]["audit_decision"] == "approved"
    assert snapshot["approval"]["identity_assurance"] == "backend_validated_jwt"
    assert snapshot["automatic_retry_allowed"] is False
    assert lease.token not in repr(snapshot)
    with pytest.raises(WorkflowBusyError):
        await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())


@pytest.mark.asyncio
async def test_unreconciled_executing_step_blocks_other_decisions(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED, StepStatus.PLANNED])
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    store.steps[0].status = StepStatus.EXECUTING
    snapshot = await routes.inspect_plan_recovery("session", "plan", "owner", orchestrator)
    assert snapshot["state"] == "unreconciled_execution"
    execute = AsyncMock()
    monkeypatch.setattr(orchestrator, "_execute_step", execute)
    feedback = HumanFeedback(
        step_id=store.steps[1].id, plan_id="plan", session_id="session",
        approved=True, approval_hash=store.steps[1].approval_hash,
    )
    with pytest.raises(StepAlreadyDecidedError, match="recovery review"):
        await orchestrator.handle_step_approval(feedback, actor=actor())
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_execution_checkpoint_never_invokes_specialist():
    store = _MemoryStore([StepStatus.PLANNED])
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    specialist = type("Specialist", (), {"process": AsyncMock(return_value="synthetic result")})()
    orchestrator.registered_agents[AgentType.COMPANY.value] = specialist
    await _approve_plan_for_test(orchestrator, store)
    orchestrator.approval_workflow.store.fail_execution_checkpoint = True
    result = await orchestrator.handle_step_approval(_feedback(store.steps[0]), actor=actor())
    assert not result.success
    specialist.process.assert_not_awaited()
    assert store.steps[0].status == StepStatus.FAILED


@pytest.mark.asyncio
async def test_specialist_graph_receives_the_native_session_and_reviewed_context():
    captured = {}

    class Specialist(SpecialistAgent):
        async def _run_impl(self, messages=None, *, session=None, **kwargs):
            captured["session"] = session
            captured["context"] = kwargs["context"]
            return self._create_response("synthetic unit-test result")

    store = approval_service().store
    storage = CosmosCheckpointStorage(
        store, "plan", chain_id="execution", agent_session=AgentSession(session_id="session")
    )
    result = await run_approved_step(
        Specialist(name="unit", description="unit"), "reviewed action",
        {"ticker": "TEST", "planned_tools": ["get_company_profile"]},
        session_id="session", storage=storage,
    )
    assert result == "synthetic unit-test result"
    assert isinstance(captured["session"], AgentSession)
    assert captured["session"].session_id == "session"
    assert captured["context"]["planned_tools"] == ["get_company_profile"]


@pytest.mark.asyncio
async def test_reviewed_iq_step_keeps_delegated_assertion_out_of_storage(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.SEC
    step.tools = ["iq_foundry_filings"]
    step.parameters = {"ticker": "TEST", "iq_topic": "risk_factors"}
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    assertion = "test-only-delegated-assertion-canary"
    resolver = AsyncMock(return_value=SimpleNamespace(text="reviewed result", metadata={"source": "authorized"}))
    module = ModuleType("app.services.iq_step_resolver")
    module.resolve_iq_step = resolver
    monkeypatch.setitem(sys.modules, module.__name__, module)

    result = await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion=assertion)
    assert result.success and result.result == "reviewed result"
    assert resolver.await_args.args[2] == assertion
    assert assertion not in repr(orchestrator.approval_workflow.store.items)
    assert all(assertion not in repr(call.args[0].model_dump()) for call in store.add_message.await_args_list)


@pytest.mark.asyncio
async def test_iq_result_cannot_persist_the_delegated_assertion(monkeypatch):
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.SEC
    step.tools = ["iq_foundry_filings"]
    step.parameters = {"ticker": "TEST", "iq_topic": "risk_factors"}
    store.add_message = AsyncMock()
    orchestrator = _orchestrator(store, require_plan=True)
    await _approve_plan_for_test(orchestrator, store)
    assertion = "test-only-delegated-assertion-canary"
    module = ModuleType("app.services.iq_step_resolver")
    module.resolve_iq_step = AsyncMock(return_value=SimpleNamespace(text=assertion, metadata={}))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    result = await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion=assertion)
    assert not result.success
    assert assertion not in repr(orchestrator.approval_workflow.store.items)
    assert all(assertion not in repr(call.args[0].model_dump()) for call in store.add_message.await_args_list)


@pytest.mark.asyncio
async def test_file_checkpoint_payload_never_contains_delegated_assertion(monkeypatch):
    from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value
    from durable_test_utils import DurableStoreDouble

    root = Path(".p03-final-source") / f"token-file-{uuid.uuid4().hex}"
    store = _MemoryStore([StepStatus.PLANNED])
    step = store.steps[0]
    step.agent = AgentType.SEC
    step.tools = ["iq_foundry_filings"]
    step.parameters = {"ticker": "TEST", "iq_topic": "risk_factors"}
    store.add_message = AsyncMock()
    orchestrator = TaskOrchestrator(
        Settings(_env_file=None, REQUIRE_PLAN_APPROVAL=True),
        cosmos_store=store,
        approval_workflow=DurableApprovalWorkflow(
            DurableStoreDouble(), checkpoint_backend="file", file_root=str(root)
        ),
    )
    assertion = "test-only-delegated-assertion-canary"
    module = ModuleType("app.services.iq_step_resolver")
    module.resolve_iq_step = AsyncMock(return_value=SimpleNamespace(text="reviewed result", metadata={}))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    try:
        await _approve_plan_for_test(orchestrator, store)
        assert (await orchestrator.handle_step_approval(_feedback(step), actor=actor(), assertion=assertion)).success
        files = list(root.rglob("*.json"))
        assert files
        for path in files:
            decoded = decode_checkpoint_value(json.loads(path.read_text(encoding="utf-8")), allowed_types=frozenset())
            assert assertion not in repr(decoded)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_iq_tools_are_flagged_and_required_parameters_are_reviewed(monkeypatch):
    monkeypatch.setenv("IQ_FOUNDRY_ENABLED", "true")
    orchestrator = _orchestrator(_MemoryStore([]))
    assert "iq_foundry_filings" in orchestrator.available_agents[AgentType.SEC.value]["tools"]
    assert "iq_web_news" not in orchestrator.available_agents[AgentType.COMPANY.value]["tools"]
    plan, steps = orchestrator._convert_plan_steps_to_models(
        [PlanStep(1, "Review filing risks", "SEC_Agent", "iq_foundry_filings", {"iq_topic": "risk_factors"})],
        input_task=InputTask(description="research"), session_id="session", user_id="owner", ticker="TEST",
    )
    assert steps[0].parameters == {"iq_topic": "risk_factors", "ticker": "TEST"}
    reviewed = steps[0].approval_hash
    steps[0].parameters["iq_topic"] = "business_overview"
    assert steps[0].approval_hash != reviewed
    with pytest.raises(PlanParsingError, match="unsupported reviewed topic"):
        orchestrator._convert_plan_steps_to_models(
            [PlanStep(1, "Review filing risks", "SEC_Agent", "iq_foundry_filings", {"iq_topic": "other"})],
            input_task=InputTask(description="research"), session_id="session", user_id="owner", ticker="TEST",
        )


def test_work_iq_resource_path_must_come_from_user_objective(monkeypatch):
    monkeypatch.setenv("IQ_WORK_ENABLED", "true")
    monkeypatch.setenv("IQ_WORK_BOUNDARY_SIGNOFF", "true")
    orchestrator = _orchestrator(_MemoryStore([]))
    proposed = [
        PlanStep(
            1, "Read the approved file", "Company_Agent", "iq_work_read",
            {"work_path": "/customer/approved/report", "iq_question": "summarize"},
        )
    ]
    with pytest.raises(PlanParsingError, match="explicitly supplied"):
        orchestrator._convert_plan_steps_to_models(
            proposed, input_task=InputTask(description="Summarize my files"),
            session_id="session", user_id="owner", ticker=None,
        )
    _, steps = orchestrator._convert_plan_steps_to_models(
        proposed, input_task=InputTask(description="Summarize /customer/approved/report"),
        session_id="session", user_id="owner", ticker=None,
    )
    assert steps[0].parameters["work_path"] == "/customer/approved/report"
    proposed[0].parameters["iq_question"] = "Unredacted free-text request"
    with pytest.raises(PlanParsingError, match="question token"):
        orchestrator._convert_plan_steps_to_models(
            proposed, input_task=InputTask(description="Summarize /customer/approved/report"),
            session_id="session", user_id="owner", ticker=None,
        )
