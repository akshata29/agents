"""
Company Agent

Microsoft Agent Framework compliant agent for company intelligence and market data analysis.
Integrates real data providers (FMP, Yahoo Finance MCP Server) following MAF patterns.

Uses native MAF function calling - tools are defined as Python functions with type hints,
and the framework automatically handles function calling via Azure AI Agents.
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Dict, List, Optional, AsyncIterable, Annotated
from datetime import date, timedelta
import structlog
import json
import re

# Microsoft Agent Framework imports
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, MCPStreamableHTTPTool, Message
from .base import AgentExecutionError, DataUnavailableError, SpecialistAgent
from agent_framework.observability import get_tracer
from pydantic import Field

from ..helpers.fmputils import FMPProviderError, FMPUtils
from .tool_parameters import validate_tool_parameters

from types import SimpleNamespace
from urllib.parse import urlsplit

from ..maf.mcp_adapter import _validate_server_url
from opentelemetry.trace import SpanKind

logger = structlog.get_logger(__name__)


class CompanyAgent(SpecialistAgent):
    """
    Company Analyst Agent - Financial intelligence specialist (MAF compliant).
    
    Exposes Yahoo Finance MCP Server tools and FMP tools to the planner.
    The planner specifies which specific MCP tool to call in the task.
    
    Available MCP Tools (exposed to planner):
    - get_stock_info: Current stock data and metrics from Yahoo Finance
    - get_historical_stock_prices: Historical OHLCV data from Yahoo Finance
    - get_yahoo_finance_news: Latest news from Yahoo Finance
    - get_recommendations: Analyst recommendations from Yahoo Finance
    - get_company_profile: Company profile from FMP
    - get_financial_metrics: Financial metrics from FMP
    
    The agent calls the specific MCP tool based on what the planner requested.
    """
    
    SYSTEM_PROMPT = """You are an AI Agent with deep knowledge about stock markets, 
company information, company news, analyst recommendations, and company financial data and metrics. 

The task you receive will specify which specific MCP tool or function to use.
Your role is to analyze the data returned and provide insights.

Be data-driven, factual, and provide actionable insights."""

    def __init__(
        self,
        name: str = "CompanyAgent",
        description: str = "Company intelligence and market data specialist",
        chat_client: Any = None,
        model: Optional[str] = None,
        fmp_api_key: Optional[str] = None,
        mcp_server_url: Optional[str] = None,
        mcp_api_key: Optional[str] = None,
    ):
        """Initialize Company Agent with MCP Server integration."""
        logger.info(
            "CompanyAgent.__init__ called",
            name=name,
            has_chat_client=chat_client is not None,
            model=model,
            has_fmp_key=fmp_api_key is not None,
            mcp_configured=bool(mcp_server_url)
        )
        
        super().__init__(name=name, description=description)
        
        # Store custom attributes
        self.chat_client = chat_client
        self.model = model
        self.system_prompt = self.SYSTEM_PROMPT
        self._tracer = get_tracer()
        
        # Initialize data providers
        self.fmp_utils = FMPUtils(fmp_api_key) if fmp_api_key else None
        self.mcp_server_url = mcp_server_url or "http://127.0.0.1:8001/mcp"
        self._mcp_api_key = mcp_api_key
        
        logger.info(
            "CompanyAgent initialized with MCP Server tools",
            mcp_configured=bool(self.mcp_server_url),
            has_fmp_utils=self.fmp_utils is not None,
            agent_name=self.name
        )
    
    @staticmethod
    def _usable_yahoo_text(value: str, *, require_rows: bool = False) -> bool:
        text = value.strip()
        if not text or re.match(r"^(error\b|no (news|recommendations|data|articles)\b|company ticker\b.*not found)", text, re.I):
            return False
        if text.lower() in {"[]", "{}", "null", "none"}:
            return False
        if require_rows:
            try:
                rows = json.loads(text)
            except ValueError:
                return False
            return isinstance(rows, list) and any(isinstance(row, dict) and row for row in rows)
        return True

    @asynccontextmanager
    async def _yahoo_session(self, allowed_tools: set[str]):
        _validate_server_url(self.mcp_server_url)
        parts = urlsplit(self.mcp_server_url)
        if (
            not parts.path.rstrip("/").endswith("/mcp")
            or parts.username or parts.password or parts.query or parts.fragment
        ):
            raise ValueError("Yahoo MCP requires a Streamable HTTP endpoint")
        if not self._mcp_api_key:
            raise ValueError("Yahoo MCP authentication is not configured")
        client = MCPStreamableHTTPTool(
            "yahoo_finance", self.mcp_server_url, allowed_tools=sorted(allowed_tools),
            static_headers={"X-API-Key": self._mcp_api_key},
            load_prompts=False, tool_result_content="content_only",
        )
        try:
            await client.connect()

            class Session:
                async def call_tool(self, name, arguments):
                    if name not in allowed_tools:
                        raise ValueError("MCP tool was not reviewed")
                    content = await client.call_tool(name, **arguments)
                    if isinstance(content, str):
                        content = [SimpleNamespace(text=content)]
                    return SimpleNamespace(content=content, isError=False)

            yield Session()
        finally:
            await client.close()

    @staticmethod
    def get_tools_info() -> Dict[str, Dict[str, Any]]:
        """
        Get information about all available MCP and FMP tools.
        This is exposed to the planner so it knows exactly what tools are available.
        
        Returns dict with tool names as keys and metadata as values.
        """
        return {
            "get_stock_info": {
                "description": "Get comprehensive stock data from Yahoo Finance including current price, market cap, P/E ratios, dividends, and financial metrics",
                "parameters": "ticker (string)",
                "mcp_tool": "get_stock_info",
                "source": "Yahoo Finance MCP Server"
            },
            "get_historical_stock_prices": {
                "description": "Get historical OHLCV (Open, High, Low, Close, Volume) data for price analysis and trends",
                "parameters": "ticker (string), period (string: 1mo/1y/etc), interval (string: 1d/1wk/etc)",
                "mcp_tool": "get_historical_stock_prices",
                "source": "Yahoo Finance MCP Server"
            },
            "get_yahoo_finance_news": {
                "description": "Retrieve latest news articles and press releases from Yahoo Finance",
                "parameters": "ticker (string)",
                "mcp_tool": "get_yahoo_finance_news",
                "source": "Yahoo Finance MCP Server"
            },
            "get_recommendations": {
                "description": "Get analyst recommendations, upgrades/downgrades, target prices, and rating distribution",
                "parameters": "ticker (string), recommendation_type (string: recommendations/upgrades_downgrades)",
                "mcp_tool": "get_recommendations",
                "source": "Yahoo Finance MCP Server"
            },
            "get_company_profile": {
                "description": "Get company profile from FMP including industry, sector, business description, CEO, employees",
                "parameters": "ticker (string)",
                "mcp_tool": None,
                "source": "FMP API"
            },
            "get_financial_metrics": {
                "description": "Get financial metrics from FMP including revenue, margins, profitability ratios (last 4 years)",
                "parameters": "ticker (string), years (int: default 4)",
                "mcp_tool": None,
                "source": "FMP API"
            }
        }
    
    @property
    def capabilities(self) -> List[str]:
        """Agent capabilities (list of available tools)."""
        return list(self.get_tools_info().keys())
    
    async def _run_impl(
        self,
        messages: str | Message | list[str] | list[Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any
    ) -> AgentResponse:
        """
        Execute company analysis task (MAF required method).
        
        Args:
            messages: The message(s) to process
            thread: The conversation thread (optional)
            **kwargs: Additional context (ticker, context dict, etc.)
            
        Returns:
            AgentResponse containing the agent's analysis
        """
        # Normalize input messages to a list
        normalized_messages = self._normalize_messages(messages)
        
        if not normalized_messages:
            response_message = Message(
                role="assistant",
                contents=[Content.from_text(text="Hello! I'm a company intelligence agent. Please provide a ticker symbol.")]
            )
            return AgentResponse(messages=[response_message])
        
        # Get context from kwargs
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        
        # Log what we received
        logger.info(
            "CompanyAgent.run() - checking ticker sources",
            ticker_from_context=context.get("ticker"),
            ticker_from_kwargs=kwargs.get("ticker"),
            final_ticker=ticker,
            session_id=session_id,
            all_kwargs_keys=list(kwargs.keys())
        )
        
        # Extract task from last message
        last_message = normalized_messages[-1]
        task = last_message.text if hasattr(last_message, 'text') else str(last_message)
        
        logger.info(
            "CompanyAgent starting",
            task_length=len(task),
            ticker=ticker,
            context_keys=list(context.keys())
        )
        
        # Parse task to determine which specific MCP tool(s) to call
        # The planner should specify tool names like "Function: get_recommendations"
        logger.info(f"Determining which MCP tools to call for task")
        market_data = await self._fetch_data_for_task(ticker, task, context)
        if not market_data:
            raise DataUnavailableError("company")
        
        # Build analysis prompt with real data
        prompt = self._build_analysis_prompt_with_data(task, ticker, market_data, context)
        
        logger.debug(
            "CompanyAgent prompt built with data",
            ticker=ticker,
            prompt_length=len(prompt),
            data_sources=list(market_data.keys())
        )
        
        # Execute with Azure AI Agents
        try:
            logger.info(f"CompanyAgent calling LLM for {ticker}")
            response = await self._execute_llm(prompt, session_id=session_id)
            
            logger.info(
                f"CompanyAgent LLM response received",
                ticker=ticker,
                response_length=len(response) if response else 0
            )
            
            result_text = f"""## Company Analysis for {ticker}

{response}

---
*Analysis provided by CompanyAgent using market data APIs and financial databases*
"""
            
            # Track artifacts
            artifacts = context.get("artifacts", [])
            artifacts.append({
                "type": "company_profile",
                "ticker": ticker,
                "content": response,
                "agent": self.name
            })
            context["artifacts"] = artifacts
            
            logger.info(
                f"CompanyAgent completed successfully",
                ticker=ticker,
                artifacts_count=len(artifacts)
            )
            
            return self._create_response(result_text)
            
        except Exception as e:
            logger.error("Company agent execution failed", error_type=type(e).__name__, ticker=ticker)
            raise AgentExecutionError(f"Company analysis failed for {ticker}: {e}") from e
    
    async def _fetch_data_for_task(
        self,
        ticker: str,
        task: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Intelligently call specific MCP tools based on what the task requests.

        The planner's task should mention which function/tool to use.
        Examples:
          - "Function: get_recommendations" → Call get_recommendations MCP tool
          - "Function: get_yahoo_finance_news" → Call get_yahoo_finance_news MCP tool
          - "Gather analyst recommendations and latest news" → Call both tools

        Args:
            ticker: Stock ticker symbol
            task: The specific task from the planner
            context: Additional context

        Returns:
            Dictionary containing data from the called MCP tools
        """
        data: Dict[str, Any] = {}
        task_lower = task.lower()

        try:
            tools_to_call: set[str] = set()
            explicit_function_detected = False
            default_inference_used = False

            if (
                "function: get_stock_info" in task_lower
                or "stock info" in task_lower
                or "stock quote" in task_lower
                or "current price" in task_lower
            ):
                tools_to_call.add("get_stock_info")
                if "function: get_stock_info" in task_lower:
                    explicit_function_detected = True

            if (
                "function: get_historical_stock_prices" in task_lower
                or "historical" in task_lower
                or "price history" in task_lower
            ):
                tools_to_call.add("get_historical_stock_prices")
                if "function: get_historical_stock_prices" in task_lower:
                    explicit_function_detected = True

            if "function: get_yahoo_finance_news" in task_lower or "news" in task_lower:
                tools_to_call.add("get_yahoo_finance_news")
                if "function: get_yahoo_finance_news" in task_lower:
                    explicit_function_detected = True

            if (
                "function: get_recommendations" in task_lower
                or "analyst" in task_lower
                or "recommendation" in task_lower
                or "recommendations" in task_lower
                or "upgrade" in task_lower
                or "downgrade" in task_lower
            ):
                tools_to_call.add("get_recommendations")
                if "function: get_recommendations" in task_lower:
                    explicit_function_detected = True

            if (
                "function: get_company_profile" in task_lower
                or "company profile" in task_lower
                or "company info" in task_lower
            ):
                tools_to_call.add("get_company_profile")
                if "function: get_company_profile" in task_lower:
                    explicit_function_detected = True

            if (
                "function: get_financial_metrics" in task_lower
                or "financial metrics" in task_lower
                or "financials" in task_lower
            ):
                tools_to_call.add("get_financial_metrics")
                if "function: get_financial_metrics" in task_lower:
                    explicit_function_detected = True

            if not tools_to_call:
                logger.info("No specific tools detected in task, using default tools based on keywords")
                default_inference_used = True
                if any(word in task_lower for word in ["news", "article", "recent", "latest"]):
                    tools_to_call.add("get_yahoo_finance_news")
                if any(word in task_lower for word in ["analyst", "recommendation", "rating", "upgrade", "downgrade"]):
                    tools_to_call.add("get_recommendations")
                if any(word in task_lower for word in ["price", "stock", "quote", "market"]):
                    tools_to_call.add("get_stock_info")

            planned_tools = set(context.get("planned_tools") or [])
            if planned_tools:
                if planned_tools - set(self.get_tools_info()):
                    raise AgentExecutionError("The plan requested an unsupported company data tool")
                tools_to_call = planned_tools
                explicit_function_detected = True
                default_inference_used = False
            for tool in tools_to_call:
                validate_tool_parameters(tool, context)

            logger.info(f"Tools to call based on task analysis: {tools_to_call}")

            with self._tracer.start_as_current_span("company_agent.fetch_data", kind=SpanKind.INTERNAL) as fetch_span:
                fetch_span.set_attribute("maf.agent", self.name)
                fetch_span.set_attribute("maf.task.length", len(task) if task else 0)
                fetch_span.set_attribute(
                    "maf.tools.requested",
                    ",".join(sorted(tools_to_call)) if tools_to_call else "none",
                )
                fetch_span.set_attribute("maf.tools.explicit", explicit_function_detected)
                fetch_span.set_attribute("maf.tools.inferred", default_inference_used)
                if ticker:
                    fetch_span.set_attribute("maf.ticker", ticker)

                executed_tools: set[str] = set()

                try:
                    mcp_tools = {
                        "get_stock_info",
                        "get_historical_stock_prices",
                        "get_yahoo_finance_news",
                        "get_recommendations",
                    }
                    if tools_to_call.intersection(mcp_tools):
                        async with self._yahoo_session(tools_to_call.intersection(mcp_tools)) as session:

                                if "get_stock_info" in tools_to_call:
                                    with self._tool_span("mcp", "get_stock_info", ticker=ticker) as span:
                                        span.set_attribute("maf.tool.argument_keys", "ticker")
                                        span.set_attribute("maf.tool.ticker_missing", ticker is None)
                                        logger.info(f"Calling MCP tool: get_stock_info for {ticker}")
                                        result = await session.call_tool("get_stock_info", arguments={"ticker": ticker})
                                        if getattr(result, "isError", False) or not result.content:
                                            raise AgentExecutionError("Stock information is unavailable")
                                        raw_content = result.content[0].text if result.content else ""
                                        span.set_attribute("maf.tool.response_length", len(raw_content))
                                        stock_info_data = json.loads(raw_content) if raw_content else {}
                                        if not isinstance(stock_info_data, dict) or stock_info_data.get("error"):
                                            raise AgentExecutionError("Stock information is unavailable")
                                        span.set_attribute("maf.tool.response_keys", len(stock_info_data))
                                        fields = {
                                            "current_price": "currentPrice", "market_cap": "marketCap",
                                            "52_week_high": "fiftyTwoWeekHigh", "52_week_low": "fiftyTwoWeekLow",
                                            "pe_ratio": "trailingPE", "forward_pe": "forwardPE",
                                            "dividend_yield": "dividendYield",
                                        }
                                        data["stock_info"] = {
                                            key: stock_info_data[field]
                                            for key, field in fields.items()
                                            if stock_info_data.get(field) is not None
                                        }
                                        if not data["stock_info"]:
                                            raise AgentExecutionError("Stock information is unavailable")
                                    executed_tools.add("get_stock_info")

                                if "get_historical_stock_prices" in tools_to_call:
                                    with self._tool_span("mcp", "get_historical_stock_prices", ticker=ticker) as span:
                                        span.set_attribute("maf.tool.argument_keys", "ticker,period,interval")
                                        logger.info(f"Calling MCP tool: get_historical_stock_prices for {ticker}")
                                        result = await session.call_tool(
                                            "get_historical_stock_prices",
                                            arguments={
                                                "ticker": ticker,
                                                "period": context.get("period", "1y"),
                                                "interval": context.get("interval", "1d"),
                                            },
                                        )
                                        if getattr(result, "isError", False) or not result.content:
                                            raise AgentExecutionError("Historical prices are unavailable")
                                        raw_content = result.content[0].text if result.content else "[]"
                                        hist_data = json.loads(raw_content)
                                        span.set_attribute("maf.tool.rows", len(hist_data))
                                        if hist_data:
                                            first_close = hist_data[0].get("Close", 0)
                                            last_close = hist_data[-1].get("Close", 0)
                                            span.set_attribute("maf.tool.first_close", first_close)
                                            span.set_attribute("maf.tool.last_close", last_close)
                                            if first_close > 0:
                                                year_performance = ((last_close - first_close) / first_close) * 100
                                                high_prices = [d.get("High", 0) for d in hist_data]
                                                low_prices = [d.get("Low", 0) for d in hist_data]

                                                data["stock_performance"] = {
                                                    "period": context.get("period", "1y"),
                                                    "interval": context.get("interval", "1d"),
                                                    "period_return": f"{year_performance:.2f}%",
                                                    "period_high": max(high_prices) if high_prices else "N/A",
                                                    "period_low": min(low_prices) if low_prices else "N/A",
                                                }
                                        if "stock_performance" not in data:
                                            raise AgentExecutionError("Historical prices are unavailable")
                                    executed_tools.add("get_historical_stock_prices")

                                if "get_yahoo_finance_news" in tools_to_call:
                                    with self._tool_span("mcp", "get_yahoo_finance_news", ticker=ticker) as span:
                                        span.set_attribute("maf.tool.argument_keys", "ticker")
                                        logger.info(f"Calling MCP tool: get_yahoo_finance_news for {ticker}")
                                        result = await session.call_tool("get_yahoo_finance_news", arguments={"ticker": ticker})
                                        if getattr(result, "isError", False) or not result.content:
                                            raise AgentExecutionError("Company news is unavailable")
                                        news_text = result.content[0].text if result.content else ""
                                        if not self._usable_yahoo_text(news_text):
                                            raise AgentExecutionError("Company news is unavailable")
                                        span.set_attribute("maf.tool.response_length", len(news_text))
                                        data["company_news"] = news_text
                                    executed_tools.add("get_yahoo_finance_news")

                                if "get_recommendations" in tools_to_call:
                                    with self._tool_span("mcp", "get_recommendations", ticker=ticker) as span:
                                        span.set_attribute("maf.tool.argument_keys", "ticker,recommendation_type")
                                        logger.info(f"Calling MCP tool: get_recommendations for {ticker}")
                                        result = await session.call_tool(
                                            "get_recommendations",
                                            arguments={
                                                "ticker": ticker,
                                                "recommendation_type": context.get("recommendation_type", "recommendations"),
                                            },
                                        )
                                        if getattr(result, "isError", False) or not result.content:
                                            raise AgentExecutionError("Analyst recommendations are unavailable")
                                        recommendation_text = result.content[0].text if result.content else ""
                                        if not self._usable_yahoo_text(recommendation_text, require_rows=True):
                                            raise AgentExecutionError("Analyst recommendations are unavailable")
                                        span.set_attribute("maf.tool.response_length", len(recommendation_text))
                                        data["analyst_recommendations"] = recommendation_text
                                    executed_tools.add("get_recommendations")

                    if tools_to_call.intersection({"get_company_profile", "get_financial_metrics"}) and not self.fmp_utils:
                        raise AgentExecutionError("The FMP data provider is not configured")
                    if self.fmp_utils:
                        if "get_company_profile" in tools_to_call:
                            with self._tool_span("fmp", "get_company_profile", ticker=ticker) as span:
                                logger.info(f"Calling FMP: get_company_profile for {ticker}")
                                profile = await asyncio.to_thread(self.fmp_utils.get_company_profile, ticker)
                                if not profile:
                                    raise AgentExecutionError("Company profile is unavailable")
                                span.set_attribute("maf.tool.response_has_data", bool(profile))
                                data["company_profile"] = profile
                            executed_tools.add("get_company_profile")

                        if "get_financial_metrics" in tools_to_call:
                            with self._tool_span("fmp", "get_financial_metrics", ticker=ticker) as span:
                                logger.info(f"Calling FMP: get_financial_metrics for {ticker}")
                                metrics_df = await asyncio.to_thread(
                                    self.fmp_utils.get_financial_metrics, ticker, years=context.get("years", 4)
                                )
                                if metrics_df is not None and not metrics_df.empty:
                                    rows, cols = getattr(metrics_df, "shape", (0, 0))
                                    span.set_attribute("maf.tool.rows", rows)
                                    span.set_attribute("maf.tool.columns", cols)
                                    data["financial_metrics"] = metrics_df.to_markdown()
                                else:
                                    span.set_attribute("maf.tool.rows", 0)
                                    span.set_attribute("maf.tool.columns", 0)
                                    raise AgentExecutionError("Financial metrics are unavailable")
                            executed_tools.add("get_financial_metrics")

                    logger.info(
                        f"Data fetched successfully for {ticker}",
                        tools_called=list(tools_to_call),
                        data_keys=list(data.keys()),
                    )
                except FMPProviderError as inner_exc:
                    fetch_span.set_attribute("error.type", type(inner_exc).__name__)
                    fetch_span.set_attribute("maf.fetch.success", False)
                    raise DataUnavailableError("company", inner_exc.status_code) from None
                except Exception as inner_exc:
                    fetch_span.set_attribute("error.type", type(inner_exc).__name__)
                    fetch_span.set_attribute("maf.fetch.success", False)
                    raise DataUnavailableError("company") from None
                else:
                    fetch_span.set_attribute("maf.fetch.success", True)
                finally:
                    fetch_span.set_attribute(
                        "maf.tools.executed",
                        ",".join(sorted(executed_tools)) if executed_tools else "none",
                    )
                    fetch_span.set_attribute("maf.tools.executed_count", len(executed_tools))

            return data

        except AgentExecutionError:
            raise
        except Exception as exc:
            logger.warning("Company data unavailable", error_type=type(exc).__name__)
            raise DataUnavailableError("company") from None
    
    def _build_analysis_prompt_with_data(
        self,
        task: str,
        ticker: str,
        market_data: Dict[str, Any],
        context: Dict[str, Any]
    ) -> str:
        """
        Build analysis prompt with ONLY the data that was fetched.
        
        The task from the planner specifies exactly what to analyze,
        so we only include the relevant data sections and ask the LLM
        to focus on that specific aspect.
        """
        # Build data sections dynamically based on what was actually fetched
        data_sections = []
        
        if 'company_profile' in market_data:
            data_sections.append(f"### Company Profile:\n{market_data['company_profile']}")
        
        if 'stock_info' in market_data:
            data_sections.append(f"### Stock Information:\n{market_data['stock_info']}")
        
        if 'financial_metrics' in market_data:
            data_sections.append(
                f"### Financial Metrics (Last {context.get('years', 4)} Years):\n"
                f"{market_data['financial_metrics']}\n"
                "Revenue, EBITDA and net income are in millions of each period's reporting currency."
            )
        
        if 'stock_performance' in market_data:
            data_sections.append(f"### Stock Performance:\n{market_data['stock_performance']}")
        
        if 'analyst_recommendations' in market_data:
            data_sections.append(f"### Analyst Recommendations:\n{market_data['analyst_recommendations']}")
        
        if 'company_news' in market_data:
            data_sections.append(f"### Recent News:\n{market_data['company_news']}")
        
        # Join all data sections
        data_content = "\n\n".join(data_sections) if data_sections else "No data available"
        
        # Build focused prompt based on the specific task
        prompt = f"""Task: {task}

Stock Ticker: {ticker}

## Available Data:

{data_content}

---

Based on the data provided above, please analyze and provide insights specifically for the task requested.
Focus ONLY on what the task is asking for - do not provide unnecessary information.
Be data-driven, factual, and concise. Structure your response with clear headings."""
        
        return prompt
    
    def _build_analysis_prompt(
        self,
        task: str,
        ticker: Optional[str],
        context: Dict[str, Any]
    ) -> str:
        """Build analysis prompt (legacy method - kept for compatibility)."""
        scope = context.get("scope", ["profile", "metrics", "news"])
        
        prompt = f"""Perform comprehensive company analysis for {ticker or 'the specified company'}.

Task: {task}

Analysis Scope: {', '.join(scope)}

Please provide:
1. Company Profile: Industry, sector, market cap, business description
2. Latest Financial Metrics: Revenue, margins, P/E ratio, growth rates
3. Stock Performance: Current price, 52-week range, trends
4. Analyst Consensus: Recommendations, target price, ratings distribution
5. Recent News: Key developments and market sentiment

Structure your response with clear headings and data-driven insights.
Include specific numbers and dates where available."""
        
        return prompt
    
    
    
    

    @contextmanager
    def _tool_span(
        self,
        provider: str,
        tool_name: str,
        *,
        ticker: Optional[str] = None,
    ):
        """Create a child span for an external tool invocation."""
        span_name = f"invoke_tool.{provider}.{tool_name}"
        with self._tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT) as span:
            span.set_attribute("maf.agent", self.name)
            span.set_attribute("maf.tool.provider", provider)
            span.set_attribute("maf.tool.name", tool_name)
            if ticker:
                span.set_attribute("maf.ticker", ticker)
            try:
                yield span
            except Exception as exc:
                span.record_exception(exc)
                span.set_attribute("maf.tool.success", False)
                raise
            else:
                span.set_attribute("maf.tool.success", True)
