"""
Forecaster Agent

Microsoft Agent Framework compliant agent for stock price prediction and forecasting.
Uses technical analysis, sentiment analysis, and market data to make predictions.
"""

import asyncio
from typing import Any, Dict, List, Optional, AsyncIterable
from datetime import date, timedelta
import structlog
import json

# Microsoft Agent Framework imports
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, Message
from .base import AgentExecutionError, DataUnavailableError, SpecialistAgent

logger = structlog.get_logger(__name__)


class ForecasterAgent(SpecialistAgent):
    """
    Forecaster Agent - Stock price prediction specialist (MAF compliant).
    
    Exposes forecasting tools to the planner.
    The planner specifies which specific forecasting tool to call in the task.
    
    Available Tools (exposed to planner):
    - predict_stock_movement: Evidence-attributed scenario analysis (no point price prediction)
    - analyze_sentiment: Analyze sentiment from news and social media
    - technical_forecast: Technical analysis-based price prediction
    
    The agent uses data from other agents (company news, analyst recommendations,
    technical indicators) to make informed predictions.
    """
    
    SYSTEM_PROMPT = """You are an AI Agent that builds evidence-attributed scenario analyses for equities.

<<PROTECTED:DISCLOSURE-ABSTENTION BEGIN>>
Rules (non-negotiable):
1. Do NOT predict point price movements, one-week price changes, or probabilities of price direction. No
   price targets and no Buy/Hold/Sell calls.
2. Express outlook only as bull and bear SCENARIOS. Every scenario factor must cite the supplied data it
   comes from (source agent / tool / date). Never introduce facts that are not in the supplied data.
3. Where valuation is discussed, use only multiples or ranges present in the supplied data and state the
   uncertainty bounds and assumptions; do not invent ranges.
4. If the supplied data is thin or missing, say what is missing and abstain from scenarios that depend on it.
5. This is informational analysis, not personalised investment advice.
<<PROTECTED:DISCLOSURE-ABSTENTION END>>

Be conservative, transparent about uncertainty, and concise."""

    def __init__(
        self,
        name: str = "ForecasterAgent",
        description: str = "Stock price forecasting and prediction specialist",
        chat_client: Any = None,
        model: Optional[str] = None
    ):
        """Initialize Forecaster Agent."""
        logger.info(
            "ForecasterAgent.__init__ called",
            name=name,
            has_chat_client=chat_client is not None,
            model=model
        )
        
        super().__init__(name=name, description=description)
        
        # Store custom attributes
        self.chat_client = chat_client
        self.model = model
        self.system_prompt = self.SYSTEM_PROMPT
        
        logger.info(
            "ForecasterAgent initialized",
            agent_name=self.name
        )
    
    @staticmethod
    def get_tools_info() -> Dict[str, Dict[str, Any]]:
        """
        Get information about all available forecasting tools.
        This is exposed to the planner so it knows exactly what tools are available.
        
        Returns dict with tool names as keys and metadata as values.
        """
        return {
            "predict_stock_movement": {
                "description": "Evidence-attributed bull/bear scenario analysis (tool name kept for planner compatibility). Does not predict price moves, price targets or ratings; abstains where data is missing.",
                "parameters": "ticker (string), analysis_data (dict with news, recommendations, etc.)",
                "source": "LLM Analysis"
            },
            "analyze_positive_developments": {
                "description": "Identify and analyze 2-4 most important positive developments from company news and data. Focus on factors that could drive stock price up.",
                "parameters": "ticker (string), news_data (string), recommendations (string)",
                "source": "LLM Analysis"
            },
            "analyze_potential_concerns": {
                "description": "Identify and analyze 2-4 most important potential concerns from company news and data. Focus on risk factors that could drive stock price down.",
                "parameters": "ticker (string), news_data (string), recommendations (string)",
                "source": "LLM Analysis"
            },
            "technical_forecast": {
                "description": "Technical-indicator scenario context (no price prediction) using chart patterns, indicators and price trends",
                "parameters": "ticker (string), technical_data (dict)",
                "source": "Technical Analysis"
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
        Execute forecasting task (MAF required method).
        
        Args:
            messages: The message(s) to process
            thread: The conversation thread (optional)
            **kwargs: Additional context (ticker, context dict, analysis_data, etc.)
            
        Returns:
            AgentResponse containing the forecast analysis
        """
        # Normalize input messages to a list
        normalized_messages = self._normalize_messages(messages)
        
        if not normalized_messages:
            response_message = Message(
                role="assistant",
                contents=[Content.from_text(text="Hello! I'm a forecasting agent. Please provide analysis data for prediction.")]
            )
            return AgentResponse(messages=[response_message])
        
        # Get context from kwargs
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        
        # Log what we received
        logger.info(
            "ForecasterAgent.run() - checking sources",
            ticker=ticker,
            context_keys=list(context.keys()),
            all_kwargs_keys=list(kwargs.keys())
        )
        
        # Extract task from last message
        last_message = normalized_messages[-1]
        task = last_message.text if hasattr(last_message, 'text') else str(last_message)
        
        logger.info(
            "ForecasterAgent starting",
            task_length=len(task),
            ticker=ticker,
            context_keys=list(context.keys())
        )
        
        # Determine which forecasting tool to use based on the task
        planned_tools = context.get("planned_tools") or []
        if planned_tools:
            if len(planned_tools) != 1 or planned_tools[0] not in self.get_tools_info():
                raise AgentExecutionError("The plan requested an unsupported forecasting tool")
            tool_name = planned_tools[0]
        else:
            tool_name = self._determine_tool_from_task(task)
        
        logger.info(f"Using forecasting tool: {tool_name}")

        sources = (
            context.get("session_context") or context.get("dependency_artifacts") or context.get("artifacts") or []
        )
        if not any(isinstance(item, dict) and (item.get("content") or item.get("output")) for item in sources):
            raise DataUnavailableError("research")
        
        # Build analysis prompt based on tool and available data
        prompt = self._build_forecast_prompt(task, ticker, tool_name, context)
        
        logger.debug(
            "ForecasterAgent prompt built",
            ticker=ticker,
            tool=tool_name,
            prompt_length=len(prompt)
        )
        
        # Execute with Azure AI Agents
        try:
            logger.info(f"ForecasterAgent calling LLM for {ticker}")
            response = await self._execute_llm(prompt, session_id=session_id)
            
            logger.info(
                f"ForecasterAgent LLM response received",
                ticker=ticker,
                response_length=len(response) if response else 0
            )
            
            result_text = f"""## Forecast Analysis for {ticker}

{response}

---
*Forecast provided by ForecasterAgent using {tool_name}*
"""
            
            # Track artifacts
            artifacts = context.get("artifacts", [])
            artifacts.append({
                "type": "forecast",
                "ticker": ticker,
                "tool": tool_name,
                "content": response,
                "agent": self.name
            })
            context["artifacts"] = artifacts
            
            logger.info(
                f"ForecasterAgent completed successfully",
                ticker=ticker,
                tool=tool_name,
                artifacts_count=len(artifacts)
            )
            
            return self._create_response(result_text)
            
        except Exception as e:
            logger.error("Forecaster agent execution failed", error_type=type(e).__name__, ticker=ticker)
            raise AgentExecutionError(f"Forecast analysis failed for {ticker}: {e}") from e
    
    def _determine_tool_from_task(self, task: str) -> str:
        """Determine which forecasting tool to use based on the task."""
        task_lower = task.lower()
        
        if "positive development" in task_lower or "positive factor" in task_lower:
            return "analyze_positive_developments"
        elif "concern" in task_lower or "risk" in task_lower or "negative" in task_lower:
            return "analyze_potential_concerns"
        elif "technical" in task_lower:
            return "technical_forecast"
        elif "predict" in task_lower or "forecast" in task_lower or "movement" in task_lower or "price" in task_lower:
            return "predict_stock_movement"
        else:
            # Default to prediction
            return "predict_stock_movement"
    
    def _build_forecast_prompt(
        self,
        task: str,
        ticker: str,
        tool_name: str,
        context: Dict[str, Any]
    ) -> str:
        """
        Build forecasting prompt based on the specific tool and available data.
        
        For synthesis agents like Forecaster, uses session_context (ALL previous steps).
        Falls back to dependency_artifacts for backward compatibility.
        """
        # First priority: session_context (comprehensive context for synthesis agents)
        session_context = context.get("session_context", [])
        
        # Fallback: dependency_artifacts (explicit dependencies only)
        if not session_context:
            session_context = context.get("dependency_artifacts", [])
        
        # Further fallback: legacy artifacts list
        if not session_context:
            session_context = context.get("artifacts", [])
        
        logger.info(
            "Building forecast prompt with context",
            num_artifacts=len(session_context),
            tool_name=tool_name,
            context_keys=list(context.keys()),
            source="session_context" if context.get("session_context") else "dependency_artifacts" if context.get("dependency_artifacts") else "legacy_artifacts"
        )
        
        # Log each artifact for debugging
        for idx, artifact in enumerate(session_context):
            logger.info(
                f"Artifact {idx + 1}",
                step_order=artifact.get("step_order"),
                type=artifact.get("type"),
                agent=artifact.get("agent"),
                tools=artifact.get("tools"),
                has_content=bool(artifact.get("content")),
            )
        
        # Extract data from ALL previous steps
        news_data = None
        recommendations_data = None
        stock_data = None
        company_data = None
        fundamentals_data = None
        technical_data = None
        
        for artifact in session_context:
            content = artifact.get("content", "")
            artifact_type = artifact.get("type", "")
            tools_used = artifact.get("tools", [])
            agent = artifact.get("agent", "")
            step_order = artifact.get("step_order", 0)
            
            logger.info(
                f"Processing artifact from step {step_order}",
                type=artifact_type,
                agent=agent,
                tools=tools_used,
                has_content=bool(content)
            )
            
            # Check for news data
            if "get_yahoo_finance_news" in tools_used or "news" in agent.lower():
                news_data = content
                logger.info(f"✓ Found news data from step {step_order} ({agent})")
            
            # Check for recommendations
            if "get_recommendations" in tools_used:
                recommendations_data = content
                logger.info(f"✓ Found recommendations data from step {step_order} ({agent})")
            
            # Check for stock/company data
            if "get_stock_info" in tools_used or "company" in agent.lower():
                if not company_data:  # Take first occurrence
                    company_data = content
                    logger.info(f"✓ Found company data from step {step_order} ({agent})")
            
            # Check for fundamentals
            if "fundamental" in agent.lower() or "earnings" in agent.lower():
                fundamentals_data = content
                logger.info(f"✓ Found fundamentals data from step {step_order} ({agent})")
            if "technical" in agent.lower() or any(
                tool in {"indicators", "price_data", "chart_patterns"} for tool in tools_used
            ):
                technical_data = content
        
        logger.info(
            "Data extraction summary from session context",
            has_news=bool(news_data),
            has_recommendations=bool(recommendations_data),
            has_company_data=bool(company_data),
            has_stock_data=bool(stock_data),
            has_fundamentals=bool(fundamentals_data),
            total_artifacts=len(session_context)
        )
        
        # Build prompt based on the tool
        if tool_name == "analyze_positive_developments":
            prompt = f"""Task: {task}

Stock Ticker: {ticker}

## Available Data from Previous Analysis:

### Company Information:
{company_data or 'No company data available'}

### Company News:
{news_data or 'No news data available - waiting for news gathering step'}

### Analyst Recommendations:
{recommendations_data or 'No analyst recommendations available'}

### Fundamentals:
{fundamentals_data or 'No fundamentals data available'}

---

Based on the data above, identify and analyze the 2-4 MOST IMPORTANT positive developments or factors that could positively impact {ticker}'s stock price.

For each positive factor:
1. State the factor clearly and concisely
2. Explain why it's significant
3. Assess its potential impact on stock price

Keep each factor to 2-3 sentences. Focus on the most material positive developments."""
        
        elif tool_name == "analyze_potential_concerns":
            prompt = f"""Task: {task}

Stock Ticker: {ticker}

## Available Data from Previous Analysis:

### Company Information:
{company_data or 'No company data available'}

### Company News:
{news_data or 'No news data available - waiting for news gathering step'}

### Analyst Recommendations:
{recommendations_data or 'No analyst recommendations available'}

---

Based on the data above, identify and analyze the 2-4 MOST IMPORTANT potential concerns or risk factors that could negatively impact {ticker}'s stock price.

For each concern:
1. State the concern clearly and concisely
2. Explain why it's a risk
3. Assess its potential impact on stock price

Keep each concern to 2-3 sentences. Focus on the most material risks."""
        
        elif tool_name == "predict_stock_movement":
            prompt = f"""Task: {task}

Stock Ticker: {ticker}

## Available Analysis Data from Previous Steps:

### Company Information:
{company_data or 'No company data available'}

### Company News:
{news_data or 'No news data available'}

### Analyst Recommendations:
{recommendations_data or 'No analyst recommendations available'}

### Fundamentals:
{fundamentals_data or 'No fundamentals data available'}

### Stock Data:
{stock_data or 'No stock data available'}

### Technical Analysis:
{technical_data or 'No technical analysis available'}

---

Using ONLY the data above, produce a scenario analysis for {ticker}. Do NOT predict a price move,
percentage change, time-bound price forecast or price target, and do not give Buy/Hold/Sell calls.

1. **Bull scenario** - 2-3 factors, each citing the supplied source it comes from.
2. **Bear scenario** - 2-3 factors, each citing the supplied source it comes from.
3. **Valuation context** - only multiples/ranges that appear in the data above, with the stated uncertainty
   bounds and assumptions; say "not available" if none are supplied.
4. **Evidence gaps** - what data is missing and how that limits the analysis.
5. **Disclosure** - informational analysis only; not investment advice."""
        
        elif tool_name == "technical_forecast":
            if not technical_data:
                raise DataUnavailableError("technicals")
            prompt = f"""Task: {task}

Stock ticker: {ticker}
Technical analysis supplied by a prior research step:
{technical_data}

Use only this supplied evidence to describe technical scenarios and limitations.
Do not predict prices or percentages, and do not invent indicators or recommendations."""

        else:
            # Default prompt
            prompt = f"""Task: {task}

Stock Ticker: {ticker}

Available data from previous analysis steps:
{json.dumps(session_context, indent=2) if session_context else 'No prior analysis data'}

---

Provide your forecast analysis based on the task requirements and available data."""
        
        return prompt
