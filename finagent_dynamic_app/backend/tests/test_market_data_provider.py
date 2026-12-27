"""Focused provider and abstention contracts; all responses here are test doubles."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

import httpx
import pandas as pd
import pytest
import uvicorn
import requests

from app.agents.base import AgentExecutionError, DataUnavailableError
from app.agents.company_agent import CompanyAgent
from app.agents.earnings_agent import EarningsAgent
from app.agents.forecaster_agent import ForecasterAgent
from app.agents.fundamentals_agent import FundamentalsAgent
from app.agents.sec_agent import SECAgent
from app.agents.technicals_agent import TechnicalsAgent
from app.helpers import fmputils
from app.helpers.fmputils import FMPProviderError, FMPUtils


def test_stable_statements_map_current_profile_market_cap(monkeypatch):
    seen = []
    responses = {
        "income-statement": [{"date": "2025-12-31", "revenue": 100}],
        "balance-sheet-statement": [{"date": "2025-12-31"}],
        "cash-flow-statement": [{"date": "2025-12-31"}],
        "profile": [{"marketCap": 500, "sector": "Technology"}],
    }

    def fake_get(url, *, params, timeout):
        endpoint = url.rsplit("/", 1)[-1]
        seen.append((url, params.copy(), timeout))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: responses[endpoint])

    monkeypatch.setattr(fmputils.requests, "get", fake_get)
    result = FMPUtils("synthetic-unit-key").get_statements("TEST", 1)

    assert result["market_cap"] == 500
    assert len(result["income"]) == 1
    assert all("/stable/" in url and "synthetic-unit-key" not in url for url, _, _ in seen)
    assert all(params["symbol"] == "TEST" and params["apikey"] == "synthetic-unit-key" for _, params, _ in seen)


def test_provider_errors_do_not_expose_key_or_response(monkeypatch):
    def fake_get(*_args, **_kwargs):
        response = SimpleNamespace(status_code=402)
        raise requests.HTTPError("url?apikey=synthetic-unit-key", response=response)

    monkeypatch.setattr(fmputils.requests, "get", fake_get)
    with pytest.raises(FMPProviderError) as caught:
        FMPUtils("synthetic-unit-key").get_company_profile("TEST")
    assert caught.value.status_code == 402
    assert "synthetic-unit-key" not in str(caught.value)


def test_financial_metrics_join_by_date_and_do_not_invent_missing_values(monkeypatch):
    provider = FMPUtils("synthetic-unit-key")
    rows = {
        "income-statement": [
            {"date": "2025-12-31", "revenue": 0, "grossProfit": 10, "netIncome": 5},
            {"date": "2024-12-31", "revenue": 100, "grossProfit": 20, "reportedCurrency": "EUR"},
        ],
        "ratios": [
            {"date": "2024-12-31", "priceToEarningsRatio": 8},
            {"date": "2025-12-31", "priceToBookRatio": 3},
        ],
    }
    monkeypatch.setattr(provider, "_rows", lambda endpoint, **_kwargs: rows[endpoint])
    metrics = provider.get_financial_metrics("TEST", 2)

    assert metrics.loc["PE Ratio", "2024"] == 8
    assert metrics.loc["Reporting Currency", "2024"] == "EUR"
    assert metrics.loc["PB Ratio", "2025"] == 3
    assert pd.isna(metrics.loc["Gross Margin", "2025"])
    assert pd.isna(metrics.loc["PB Ratio", "2024"])


@pytest.mark.asyncio
async def test_fundamentals_use_reported_currency_and_exclude_mismatched_market_cap():
    agent = FundamentalsAgent()
    row = {"date": "2025-12-31", "reportedCurrency": "EUR"}
    agent.fmp_utils = SimpleNamespace(
        get_statements=lambda *_args: {
            "income": [{**row, "revenue": 100}],
            "balance": [{**row, "totalAssets": 200}],
            "cash_flow": [row],
            "market_cap": 500,
            "market_cap_currency": "USD",
        },
        get_financial_metrics=lambda *_args: pd.DataFrame({"2025": {"Revenue": 100}}),
    )
    data = await agent._fetch_fundamental_data("TEST", 1)
    prompt = agent._build_analysis_prompt_with_data("explain", "TEST", 1, data, {})
    assert data["periods"][0].market_cap is None
    assert "2025-12-31: EUR" in prompt
    assert "millions USD" not in prompt
    assert "market capitalization was excluded" in prompt.lower()


@pytest.mark.asyncio
async def test_fundamentals_reject_mixed_statement_currencies():
    agent = FundamentalsAgent()
    agent.fmp_utils = SimpleNamespace(
        get_statements=lambda *_args: {
            "income": [{"date": "2025-12-31", "reportedCurrency": "EUR"}],
            "balance": [{"date": "2025-12-31", "reportedCurrency": "USD"}],
            "cash_flow": [],
        },
        get_financial_metrics=lambda *_args: pd.DataFrame(),
    )
    with pytest.raises(DataUnavailableError):
        await agent._fetch_fundamental_data("TEST", 1)


def test_structured_filing_uses_requested_fiscal_period_and_real_sections(monkeypatch):
    provider = FMPUtils("synthetic-unit-key")
    monkeypatch.setattr(
        provider,
        "_rows",
        lambda *_args, **_kwargs: [
            {"fiscalYear": "2025", "period": "FY", "filingDate": "2025-08-01"},
            {"fiscalYear": "2024", "period": "FY", "filingDate": "2024-08-01"},
        ],
    )
    called = []

    def report(endpoint, **kwargs):
        called.append((endpoint, kwargs))
        return {"INCOME STATEMENTS": [{"Revenue": ["synthetic-value"]}]} if kwargs["year"] == "2024" else {}

    monkeypatch.setattr(provider, "_get_json", report)
    result = provider.get_sec_report("TEST", "2024", "10-K")
    assert result["fiscal_year"] == "2024"
    assert result["filing_content"]["INCOME STATEMENTS"]
    assert called == [("financial-reports-json", {"symbol": "TEST", "year": "2024", "period": "FY"})]
    assert "error" in provider.get_sec_report("TEST", "2020", "10-K")


def test_requested_quarter_is_not_replaced_by_a_different_period(monkeypatch):
    provider = FMPUtils("synthetic-unit-key")
    calls = []

    def report(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        return {"INCOME STATEMENTS": [{"Revenue": ["synthetic-value"]}]}

    monkeypatch.setattr(provider, "_get_json", report)
    result = provider.get_sec_report("TEST", "2020", "10-Q", "Q2")
    assert result["fiscal_year"] == "2020" and result["period"] == "Q2"
    assert calls == [("financial-reports-json", {"symbol": "TEST", "year": "2020", "period": "Q2"})]


def test_earnings_transcript_uses_requested_year_and_quarter(monkeypatch):
    provider = FMPUtils("synthetic-unit-key")
    calls = []

    def rows(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        if endpoint == "earning-call-transcript-dates":
            return [{"fiscalYear": 2024, "quarter": 2}, {"fiscalYear": 2025, "quarter": 3}]
        return [{"content": "synthetic transcript"}]

    monkeypatch.setattr(provider, "_rows", rows)
    assert provider.get_earning_calls("TEST", "2024", "Q2") == "synthetic transcript"
    assert calls[-1] == ("earning-call-transcript", {"symbol": "TEST", "year": 2024, "quarter": 2})


@pytest.mark.asyncio
async def test_sec_agent_abstains_when_only_metadata_is_available(monkeypatch):
    agent = SECAgent()
    monkeypatch.setattr(agent, "_fetch_sec_data", AsyncMock(return_value={"filing_date": "2025-01-01"}))
    llm = AsyncMock(side_effect=AssertionError("must not analyze metadata alone"))
    monkeypatch.setattr(agent, "_execute_llm", llm)

    with pytest.raises(DataUnavailableError, match="no analysis was produced"):
        await agent.process("Analyze the filing", context={"ticker": "TEST"})
    llm.assert_not_called()


@pytest.mark.asyncio
async def test_earnings_agent_abstains_on_provider_entitlement_failure(monkeypatch):
    agent = EarningsAgent()
    agent.fmp_utils = SimpleNamespace(
        get_earning_calls=lambda *_args: (_ for _ in ()).throw(FMPProviderError("transcripts", 402))
    )
    llm = AsyncMock(side_effect=AssertionError("must not analyze a missing transcript"))
    monkeypatch.setattr(agent, "_execute_llm", llm)

    with pytest.raises(DataUnavailableError, match="HTTP 402"):
        await agent.process("Analyze earnings", context={"ticker": "TEST"})
    llm.assert_not_called()


@pytest.mark.asyncio
async def test_technical_agent_rejects_missing_price_data(monkeypatch):
    from app.agents import technicals_agent

    monkeypatch.setattr(technicals_agent.YFUtils, "run_technical_analysis", lambda *_args: {"error": "missing"})
    with pytest.raises(AgentExecutionError, match="unavailable"):
        await TechnicalsAgent().process("Analyze technicals", context={"ticker": "TEST"})


@pytest.mark.asyncio
async def test_company_agent_uses_approved_planned_tool_and_fails_closed(monkeypatch):
    agent = CompanyAgent()
    agent.fmp_utils = SimpleNamespace(get_company_profile=lambda _ticker: "Actual test profile")
    data = await agent._fetch_data_for_task(
        "TEST", "Get company news", {"planned_tools": ["get_company_profile"]}
    )
    assert data == {"company_profile": "Actual test profile"}

    agent.fmp_utils = SimpleNamespace(get_company_profile=lambda _ticker: "")
    with pytest.raises(AgentExecutionError, match="unavailable"):
        await agent.process(
            "Get company profile",
            context={"ticker": "TEST", "planned_tools": ["get_company_profile"]},
        )


@pytest.mark.asyncio
async def test_company_preserves_reviewed_financial_horizon():
    agent = CompanyAgent()
    calls = []

    def metrics(ticker, *, years):
        calls.append((ticker, years))
        return pd.DataFrame({"2025": {"Revenue": 123}})

    agent.fmp_utils = SimpleNamespace(get_financial_metrics=metrics)
    context = {"ticker": "TEST", "planned_tools": ["get_financial_metrics"], "years": 5}
    data = await agent._fetch_data_for_task("TEST", "Get metrics", context)
    prompt = agent._build_analysis_prompt_with_data("Get metrics", "TEST", data, context)
    assert calls == [("TEST", 5)]
    assert "Last 5 Years" in prompt


@pytest.mark.asyncio
async def test_company_uses_authenticated_native_mcp_with_reviewed_parameters(monkeypatch):
    """Local protocol is real; Yahoo responses are synthetic test doubles."""
    from mcp_servers import main as yahoo_mcp
    from mcp_servers import yahoo_finance_server

    calls = []

    class FakeTicker:
        isin = "test"

        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, *, period, interval):
            calls.append((self.symbol, period, interval))
            return pd.DataFrame(
                {"Close": [10, 12], "High": [11, 13], "Low": [9, 10]},
                index=pd.date_range("2025-01-01", periods=2),
            )

        @property
        def upgrades_downgrades(self):
            return pd.DataFrame(
                {"Firm": ["Synthetic"], "ToGrade": ["Buy"]},
                index=pd.DatetimeIndex([pd.Timestamp.now()], name="GradeDate"),
            )

    monkeypatch.setattr(yahoo_finance_server.yf, "Ticker", FakeTicker)
    monkeypatch.setenv("MCP_API_KEY", "synthetic-mcp-test-key")
    server = uvicorn.Server(uvicorn.Config(yahoo_mcp.app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            assert (await client.post(url)).status_code == 401
        agent = CompanyAgent(mcp_server_url=url, mcp_api_key="synthetic-mcp-test-key")
        data = await agent._fetch_data_for_task(
            "TEST", "Retrieve history and upgrades",
            {
                "planned_tools": ["get_historical_stock_prices", "get_recommendations"],
                "period": "2y", "interval": "1wk", "recommendation_type": "upgrades_downgrades",
            },
        )
        assert calls == [("TEST", "2y", "1wk")]
        assert data["stock_performance"]["period"] == "2y"
        assert "Synthetic" in data["analyst_recommendations"]
        assert "1_year_return" not in data["stock_performance"]
    finally:
        server.should_exit = True
        await task


@pytest.mark.asyncio
async def test_sec_uses_reviewed_quarterly_tool_and_period(monkeypatch):
    agent = SECAgent()
    fetch = AsyncMock(return_value={
        "filing_content": {"income": "synthetic"}, "fiscal_year": "2024", "period": "Q2"
    })
    monkeypatch.setattr(agent, "_fetch_sec_data", fetch)
    monkeypatch.setattr(agent, "_execute_llm", AsyncMock(return_value="synthetic analysis"))
    await agent.process(
        "Analyze quarterly filing",
        context={"ticker": "TEST", "planned_tools": ["form_10q"], "year": "2024", "quarter": "Q2"},
    )
    fetch.assert_awaited_once_with("TEST", "2024", "10-Q", "Q2")


@pytest.mark.asyncio
async def test_sec_rejects_conflicting_form_before_provider_call(monkeypatch):
    agent = SECAgent()
    fetch = AsyncMock()
    monkeypatch.setattr(agent, "_fetch_sec_data", fetch)
    with pytest.raises(AgentExecutionError, match="conflicts"):
        await agent.process(
            "Analyze filing",
            context={"ticker": "TEST", "planned_tools": ["form_10q"], "report_type": "10-K"},
        )
    fetch.assert_not_awaited()


@pytest.mark.parametrize(
    "value,require_rows",
    [("Error: provider unavailable", False), ("No news found for this ticker.", False), ("[]", True), ("[{}]", True)],
)
def test_company_rejects_empty_or_error_yahoo_responses(value, require_rows):
    assert not CompanyAgent._usable_yahoo_text(value, require_rows=require_rows)


def test_forecaster_does_not_log_research_artifact_content():
    from structlog.testing import capture_logs

    with capture_logs() as events:
        ForecasterAgent()._build_forecast_prompt(
            "summarize", "TEST", "predict_stock_movement",
            {"session_context": [{"agent": "Company_Agent", "content": "private-artifact-canary"}]},
        )
    assert "private-artifact-canary" not in str(events)


@pytest.mark.asyncio
async def test_forecaster_abstains_without_research_evidence(monkeypatch):
    agent = ForecasterAgent()
    llm = AsyncMock(side_effect=AssertionError("must not invent research"))
    monkeypatch.setattr(agent, "_execute_llm", llm)
    with pytest.raises(DataUnavailableError, match="Prior research output"):
        await agent.process("Forecast", context={"ticker": "TEST"})
    llm.assert_not_called()


@pytest.mark.asyncio
async def test_forecaster_uses_approved_technical_tool_and_supplied_evidence(monkeypatch):
    agent = ForecasterAgent()
    llm = AsyncMock(return_value="synthetic explanation")
    monkeypatch.setattr(agent, "_execute_llm", llm)
    await agent.process(
        "Provide a forecast", context={
            "ticker": "TEST",
            "planned_tools": ["technical_forecast"],
            "session_context": [{"agent": "Technicals_Agent", "content": "synthetic technical evidence"}],
        },
    )
    assert "synthetic technical evidence" in llm.await_args.args[0]
    assert agent._determine_tool_from_task("technical forecast") == "technical_forecast"


def test_report_uses_available_session_context():
    from app.agents.report_agent import ReportAgent

    prompt = ReportAgent()._build_report_prompt(
        "TEST", [], {"session_context": [{"agent": "Company_Agent", "content": "synthetic source"}]}
    )
    assert "synthetic source" in prompt
