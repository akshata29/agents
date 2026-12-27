"""
Fundamentals Agent

Microsoft Agent Framework compliant agent for fundamental analysis.
Integrates real data providers (FMP API) following MAF patterns.
"""

import asyncio
import re
from typing import Any, Dict, List, Optional, AsyncIterable
from datetime import datetime
import structlog

# Microsoft Agent Framework imports
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, Message
from .base import AgentExecutionError, DataUnavailableError, SpecialistAgent

from ..helpers.fmputils import FMPProviderError, FMPUtils
from ..analytics import periods_from_fmp, render_scorecard_markdown

logger = structlog.get_logger(__name__)


class FundamentalsAgent(SpecialistAgent):
    """
    Fundamental Analysis Agent - Financial metrics and ratios specialist.
    
    Capabilities:
    - Fetch fundamental data (income, balance sheet, cash flow statements)
    - Compute financial ratios (ROE, ROA, profit margins, etc.)
    - Calculate Altman Z-Score (bankruptcy risk)
    - Calculate Piotroski F-Score (financial strength)
    - Analyze financial health and trends
    - Valuation metrics analysis
    
    Based on finagentsk FundamentalAnalysisAgent definition.
    """
    
    SYSTEM_PROMPT = """You are a Fundamental Analysis Agent that EXPLAINS pre-computed financial statistics.

IMPORTANT: Always use the current date provided in prompts when discussing recent data or trends.

<<PROTECTED:DISCLOSURE-ABSTENTION BEGIN>>
Rules (non-negotiable):
1. All ratios, the Piotroski F-Score and the Altman score in the prompt were computed deterministically in
   Python from the cited statements. Quote them exactly; NEVER recompute, adjust, re-derive or add figures.
2. Do not issue Buy/Hold/Sell calls, price targets, or promises of future returns. Present evidence-attributed
   strengths, concerns and uncertainty instead.
3. If the prompt says a score is unavailable or suppressed (for example Altman Z for financials and REITs),
   say so and explain the caveat; do not estimate it.
4. If data is missing, state what is missing rather than inferring it.
5. This is informational analysis, not personalised investment advice.
<<PROTECTED:DISCLOSURE-ABSTENTION END>>

Your responsibilities:
1. Describe 3-5 years of trends in the supplied statements and ratios.
2. Explain what the supplied Piotroski/Altman results mean and their limits.
3. Identify strengths, weaknesses and anomalies, each tied to a number shown in the prompt."""

    def __init__(
        self,
        name: str = "FundamentalsAgent",
        description: str = "Fundamental analysis and financial ratios specialist",
        chat_client: Any = None,  # Changed from azure_client to chat_client
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        fmp_api_key: Optional[str] = None
    ):
        """Initialize Fundamentals Agent."""
        super().__init__(name=name, description=description)
        self.chat_client = chat_client
        self.model = model
        self.tools = tools or []
        self.system_prompt = self.SYSTEM_PROMPT
        
        # Initialize data provider
        self.fmp_utils = FMPUtils(fmp_api_key) if fmp_api_key else None
    
    @property
    def capabilities(self) -> List[str]:
        """Agent capabilities."""
        return [
            "fetch_financial_statements",
            "compute_profitability_ratios",
            "compute_leverage_ratios",
            "compute_liquidity_ratios",
            "compute_efficiency_ratios",
            "calculate_altman_z_score",
            "calculate_piotroski_score",
            "analyze_financial_trends"
        ]
    
    async def _run_impl(
        self,
        messages: str | Message | list[str] | list[Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any
    ) -> AgentResponse:
        """Execute fundamental analysis (MAF required method)."""
        normalized_messages = self._normalize_messages(messages)
        if not normalized_messages:
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text(text="Hello! I'm a fundamentals agent.")])])
        
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        last_message = normalized_messages[-1]
        task = last_message.text if hasattr(last_message, 'text') else str(last_message)
        years = context.get("years", kwargs.get("years", 5))
        
        logger.info(
            "FundamentalsAgent starting",
            task_length=len(task),
            ticker=ticker,
            years=years,
            context_keys=list(context.keys())
        )
        
        # Fetch real fundamental data from FMP (raises on transport failure)
        logger.info(f"Fetching fundamental data from FMP for {ticker}")
        fundamental_data = await self._fetch_fundamental_data(ticker, years)

        # COND-RAI-04: scores are computed in Python; abstain (no LLM call) without statement data.
        periods = fundamental_data.get("periods") or []
        if not periods:
            raise DataUnavailableError("fundamentals")
        
        # Build analysis prompt with real data
        prompt = self._build_analysis_prompt_with_data(task, ticker, years, fundamental_data, context)
        
        # Check if data exists - handle DataFrames properly
        metrics = fundamental_data.get("financial_metrics")
        has_metrics = metrics is not None and (not metrics.empty if hasattr(metrics, 'empty') else bool(metrics))
        
        logger.debug(
            "FundamentalsAgent prompt built with data",
            ticker=ticker,
            prompt_length=len(prompt),
            has_metrics=has_metrics,
            periods=len(periods),
        )
        
        try:
            logger.info(f"FundamentalsAgent calling LLM for {ticker}")
            response = await self._execute_llm(prompt, session_id=session_id)
            
            logger.info(
                f"FundamentalsAgent LLM response received",
                ticker=ticker,
                response_length=len(response) if response else 0
            )
            
            result_text = f"""## Fundamental Analysis for {ticker}

{response}

---
*Fundamental analysis by FundamentalsAgent based on real financial statements and ratios*
"""
            
            # Track artifacts
            artifacts = context.get("artifacts", [])
            artifacts.append({
                "type": "fundamental_analysis",
                "title": f"Fundamental Analysis - {ticker}",
                "content": response,
                "metadata": {
                    "ticker": ticker,
                    "years": years,
                    "agent": self.name
                }
            })
            context["artifacts"] = artifacts
            
            return self._create_response(result_text)
            
        except Exception as e:
            logger.error(
                f"FundamentalsAgent error analyzing {ticker}",
                error_type=type(e).__name__,
                ticker=ticker
            )
            raise AgentExecutionError(f"Fundamental analysis failed for {ticker}: {e}") from e
    
    async def _fetch_fundamental_data(
        self,
        ticker: str,
        years: int = 5
    ) -> Dict[str, Any]:
        """
        Fetch real fundamental data from FMP API.
        
        The planner already specifies what analysis to perform,
        so we fetch all available data and let the LLM extract what's relevant.
        
        Args:
            ticker: Stock ticker symbol
            years: Number of years of historical data
            
        Returns:
            Dictionary with financial metrics, ratings, and scores
        """
        if not self.fmp_utils:
            raise DataUnavailableError("fundamentals")

        logger.info(f"Fetching fundamental data from FMP for {ticker} ({years} years)")
        try:
            statements = await asyncio.to_thread(self.fmp_utils.get_statements, ticker, years)
            financial_metrics = await asyncio.to_thread(self.fmp_utils.get_financial_metrics, ticker, years)
        except FMPProviderError as exc:
            raise DataUnavailableError("fundamentals", exc.status_code) from None
        except Exception:
            raise DataUnavailableError("fundamentals") from None

        currencies: dict[str, set[str]] = {}
        for rows in (statements.get("income"), statements.get("balance"), statements.get("cash_flow")):
            for row in rows or []:
                date = str(row.get("date") or "")
                if not date:
                    continue
                currency = str(row.get("reportedCurrency") or "").upper()
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise DataUnavailableError("fundamentals")
                currencies.setdefault(date, set()).add(currency)
        if any(len(values) != 1 for values in currencies.values()):
            raise DataUnavailableError("fundamentals")
        currency_by_date = {date: next(iter(values)) for date, values in currencies.items()}
        latest_currency = currency_by_date.get(max(currency_by_date)) if currency_by_date else None
        market_cap_currency = str(statements.get("market_cap_currency") or "").upper()
        market_cap = statements.get("market_cap") if latest_currency == market_cap_currency else None

        periods = periods_from_fmp(
            statements.get("income"),
            statements.get("balance"),
            statements.get("cash_flow"),
            market_cap=market_cap,
        )
        return {
            "financial_metrics": financial_metrics,
            "periods": periods,
            "sector": statements.get("sector"),
            "industry": statements.get("industry"),
            "sic_code": statements.get("sic_code"),
            "reporting_currencies": currency_by_date,
            "market_cap_currency_mismatch": bool(
                statements.get("market_cap") is not None and market_cap is None
            ),
            "fetched_at": datetime.now().isoformat(),
            "source": "FMP API",
        }

    def _build_analysis_prompt_with_data(
        self,
        task: str,
        ticker: str,
        years: int,
        fundamental_data: Dict[str, Any],
        context: Dict[str, Any]
    ) -> str:
        """
        Build analysis prompt with real fundamental data embedded.
        
        Args:
            task: User's analysis request
            ticker: Stock ticker symbol
            years: Number of years analyzed
            fundamental_data: Real data from FMP API
            context: Additional context
            
        Returns:
            Formatted prompt with fundamental data
        """
        financial_metrics = fundamental_data.get("financial_metrics")
        currencies = fundamental_data.get("reporting_currencies") or {}
        currency_note = ", ".join(f"{date}: {currency}" for date, currency in sorted(currencies.items(), reverse=True))
        currency_note = currency_note or "not supplied"
        
        # Get current date for temporal context
        current_date = datetime.utcnow().strftime("%B %d, %Y")
        
        # Build prompt with real data
        prompt = f"""{self.system_prompt}

IMPORTANT: Today's date is {current_date}. Use this date when discussing recent trends or current data.

User Task: {task}

## Company Information
Ticker: {ticker}
Analysis Period: {years} years
Data Source: {fundamental_data.get('source', 'FMP API')}

"""
        
        # Add financial metrics if available
        if financial_metrics is not None and not financial_metrics.empty:
            # Convert DataFrame to markdown table
            import tabulate
            metrics_table = tabulate.tabulate(
                financial_metrics,
                headers='keys',
                tablefmt='pipe',
                showindex=True
            )
            prompt += f"""## Financial Metrics ({years}-Year History)
{metrics_table}

Note: Revenue, EBITDA, and Net Income are in millions of each period's reporting currency.
Reporting currencies: {currency_note}

"""
        else:
            prompt += f"""## Financial Metrics
No financial metrics data available for {ticker}.

"""
        
        # COND-RAI-04: deterministic, source-attributed scorecard (the LLM only explains it)
        prompt += render_scorecard_markdown(
            ticker,
            fundamental_data.get("periods") or [],
            sector=fundamental_data.get("sector"),
            industry=fundamental_data.get("industry"),
            sic_code=fundamental_data.get("sic_code"),
            source=fundamental_data.get("source", "FMP API"),
        )
        if fundamental_data.get("market_cap_currency_mismatch"):
            prompt += "\nMarket capitalization was excluded because its currency could not be verified to match the statements.\n"
        prompt += f"""

---

Using ONLY the data and pre-computed scores above, explain the company's fundamentals for the user's task.
Do not recompute or alter any number. Do not give Buy/Hold/Sell calls or price targets.

1. **Financial Performance Trends** - revenue, margins and EPS across the {years}-year history shown.
2. **Financial Health** - explain the supplied Piotroski F-Score and Altman result (or the stated suppression/unavailability).
3. **Profitability and Efficiency** - ROE, ROA, margins and asset turnover as shown in the scorecard.
4. **Evidence-attributed strengths and concerns** - each point must cite a figure above; state uncertainty and data gaps.
5. **Limitations** - historical statements only; not investment advice.
"""

        return prompt
