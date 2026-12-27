"""
Technicals Agent Adapter

Wraps finagentsk Technical Analysis Agent capabilities with real data provider integration.
"""

import asyncio
from typing import Any, Dict, List, Optional, AsyncIterable
from datetime import datetime
import structlog

# Microsoft Agent Framework imports
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, Message
from .base import AgentExecutionError, DataUnavailableError, SpecialistAgent

from ..helpers.yfutils import YFUtils

logger = structlog.get_logger(__name__)


class TechnicalsAgent(SpecialistAgent):
    """
    Technical Analysis Agent - Chart patterns and indicators specialist.
    
    Capabilities:
    - Technical indicator calculations (EMA, RSI, MACD, Bollinger Bands, etc.)
    - Candlestick pattern detection
    - Support/resistance level identification
    - Trend analysis
    - Overall technical rating (buy/sell/hold)
    
    Based on finagentsk TechnicalAnalysisAgent definition.
    """
    
    SYSTEM_PROMPT = """You are a specialized Technical Analysis Agent with expertise in 
historical stock price data, technical indicators, and chart pattern recognition.

IMPORTANT: Always use the current date provided in prompts when discussing recent price action or indicator signals.

Your capabilities include:
1. Calculate and interpret multiple technical indicators:
   - EMA Crossover (short-term vs long-term trends)
   - RSI (overbought/oversold conditions)
   - MACD (momentum and trend changes)
   - Bollinger Bands (volatility and price extremes)
   - Stochastics, ATR, ADX
2. Detect candlestick patterns (hammer, engulfing, doji, etc.)
3. Identify support and resistance levels
4. Assess trend strength and direction
5. Provide overall technical rating with confidence score

Provide JSON-structured output with clear signals and an aggregated rating.
Be data-driven and explain the reasoning behind signals."""

    def __init__(
        self,
        name: str = "TechnicalsAgent",
        description: str = "Technical analysis and charting specialist",
        chat_client: Any = None,  # Changed from azure_client to chat_client
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None
    ):
        """Initialize Technicals Agent."""
        super().__init__(name=name, description=description)
        self.chat_client = chat_client
        self.model = model
        self.tools = tools or []
        self.system_prompt = self.SYSTEM_PROMPT
    
    @property
    def capabilities(self) -> List[str]:
        """Agent capabilities."""
        return [
            "calculate_technical_indicators",
            "detect_candlestick_patterns",
            "identify_support_resistance",
            "analyze_trend",
            "generate_technical_rating",
            "analyze_volume",
            "assess_momentum"
        ]
    
    async def _run_impl(
        self,
        messages: str | Message | list[str] | list[Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any
    ) -> AgentResponse:
        """Execute technical analysis (MAF required method)."""
        normalized_messages = self._normalize_messages(messages)
        if not normalized_messages:
            return AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text(text="Hello! I'm a technical analysis agent.")])])
        
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        last_message = normalized_messages[-1]
        task = last_message.text if hasattr(last_message, 'text') else str(last_message)
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        days = context.get("days", kwargs.get("days", 365))
        
        logger.info(
            "TechnicalsAgent starting",
            task_length=len(task),
            ticker=ticker,
            days=days,
            context_keys=list(context.keys())
        )
        
        # Fetch real technical analysis data
        logger.info(f"Calculating technical indicators for {ticker}")
        technical_data = await self._fetch_technical_data(ticker, days)
        
        # Build analysis prompt with real data
        prompt = self._build_analysis_prompt_with_data(task, ticker, days, technical_data, context)
        
        logger.debug(
            "TechnicalsAgent prompt built with indicators",
            ticker=ticker,
            prompt_length=len(prompt),
            has_indicators=bool(technical_data.get("indicators")),
            overall_rating=technical_data.get("signals", {}).get("overall_rating", "N/A")
        )
        
        try:
            logger.info(f"TechnicalsAgent calling LLM for {ticker}")
            response = await self._execute_llm(prompt, session_id=session_id)
            
            logger.info(
                f"TechnicalsAgent LLM response received",
                ticker=ticker,
                response_length=len(response) if response else 0
            )
            
            result_text = f"""## Technical Analysis for {ticker}

{response}

---
*Technical analysis by TechnicalsAgent based on real price data and calculated indicators*
"""
            
            # Track artifacts
            artifacts = context.get("artifacts", [])
            artifacts.append({
                "type": "technical_analysis",
                "title": f"Technical Analysis - {ticker}",
                "content": response,
                "metadata": {
                    "ticker": ticker,
                    "days": days,
                    "agent": self.name
                }
            })
            context["artifacts"] = artifacts
            
            # Return proper AgentResponse with messages
            return AgentResponse(
                messages=[
                    Message(
                        role="assistant",
                        contents=[Content.from_text(text=result_text)]
                    )
                ]
            )
            
        except Exception as e:
            logger.error(
                f"TechnicalsAgent error analyzing {ticker}",
                error_type=type(e).__name__,
                ticker=ticker
            )
            raise AgentExecutionError(f"Technical analysis failed for {ticker}: {e}") from e
    
    async def _fetch_technical_data(
        self,
        ticker: str,
        days: int = 365
    ) -> Dict[str, Any]:
        """
        Fetch real technical analysis data using YFUtils.
        
        Args:
            ticker: Stock ticker symbol
            days: Number of days of historical data
            
        Returns:
            Dictionary with technical indicators and signals
        """
        try:
            logger.info(f"Running technical analysis for {ticker} ({days} days)")
            technical_data = await asyncio.to_thread(YFUtils.run_technical_analysis, ticker, days)
            if technical_data.get("error") or not technical_data.get("indicators"):
                raise DataUnavailableError("technicals")
            return technical_data
        except AgentExecutionError:
            raise
        except Exception as exc:
            logger.warning("Technical data unavailable", error_type=type(exc).__name__)
            raise DataUnavailableError("technicals") from None
    
    def _build_analysis_prompt_with_data(
        self,
        task: str,
        ticker: str,
        days: int,
        technical_data: Dict[str, Any],
        context: Dict[str, Any]
    ) -> str:
        """
        Build analysis prompt with real technical indicators embedded.
        
        Args:
            task: User's analysis request
            ticker: Stock ticker symbol
            days: Number of days analyzed
            technical_data: Real technical data from YFUtils
            context: Additional context
            
        Returns:
            Formatted prompt with technical data
        """
        # Get current date for temporal context
        from datetime import datetime
        current_date = datetime.utcnow().strftime("%B %d, %Y")
        
        if "error" in technical_data:
            prompt = f"""{self.system_prompt}

IMPORTANT: Today's date is {current_date}.

User Task: {task}

Company: {ticker}
Period: {days} days

ERROR: {technical_data['error']}

Please inform the user that technical analysis data is not available for {ticker}.
"""
            return prompt
        indicators = technical_data.get("indicators", {})
        patterns = technical_data.get("candlestick_patterns", [])
        signals = technical_data.get("signals", {})
        
        prompt = f"""{self.system_prompt}

IMPORTANT: Today's date is {current_date}. Use this date when discussing recent price action or signals.

User Task: {task}

## Company Information
Ticker: {ticker}
Analysis Period: {days} days
Analysis Date: {technical_data.get('analysis_date', 'N/A')}
Current Price: ${indicators.get('close_price', 'N/A')}

"""
        
        # Add technical indicators
        if indicators:
            ema = indicators.get("ema", {})
            rsi = indicators.get("rsi", {})
            macd = indicators.get("macd", {})
            bb = indicators.get("bollinger_bands", {})
            stoch = indicators.get("stochastics", {})
            atr = indicators.get("atr", {})
            adx = indicators.get("adx", {})
            
            prompt += f"""## Technical Indicators

### Moving Averages (EMA)
- Short EMA (12): ${ema.get('short_ema', 'N/A'):.2f}
- Long EMA (26): ${ema.get('long_ema', 'N/A'):.2f}
- Signal: **{ema.get('signal', 'N/A').upper()}**

### RSI (Relative Strength Index)
- Value: {rsi.get('value', 'N/A'):.2f}
- Signal: **{rsi.get('signal', 'N/A').upper()}**
- Interpretation: <70 = Normal, >70 = Overbought, <30 = Oversold

### MACD (Moving Average Convergence Divergence)
- MACD Line: {macd.get('value', 'N/A'):.4f}
- Signal Line: {macd.get('signal_line', 'N/A'):.4f}
- Histogram: {macd.get('histogram', 'N/A'):.4f}
- Trend: **{macd.get('trend', 'N/A').upper()}**

### Bollinger Bands
- Upper Band: ${bb.get('upper', 'N/A'):.2f}
- Middle Band: ${bb.get('middle', 'N/A'):.2f}
- Lower Band: ${bb.get('lower', 'N/A'):.2f}
- Signal: **{bb.get('signal', 'N/A').upper()}**
- Interpretation: Price near upper = overbought, near lower = oversold

### Stochastics
- %K: {stoch.get('k', 'N/A'):.2f}
- %D: {stoch.get('d', 'N/A'):.2f}
- Signal: **{stoch.get('signal', 'N/A').upper()}**
- Interpretation: >80 = Overbought, <20 = Oversold

### ATR (Average True Range)
- Value: ${atr.get('value', 'N/A'):.2f}
- Description: Volatility measure - higher = more volatile

### ADX (Average Directional Index)
- ADX Value: {adx.get('value', 'N/A'):.2f}
- +DI: {adx.get('plus_di', 'N/A'):.2f}
- -DI: {adx.get('minus_di', 'N/A'):.2f}
- Trend Strength: **{adx.get('strength', 'N/A').upper()}**
- Direction: **{adx.get('direction', 'N/A').upper()}**
- Interpretation: ADX >25 = strong trend, <20 = weak/sideways

"""
        
        # Add candlestick patterns
        if patterns:
            prompt += f"""## Candlestick Patterns Detected

"""
            for pattern in patterns:
                prompt += f"""- **{pattern.get('pattern', 'Unknown').replace('_', ' ').title()}**
  - Type: {pattern.get('type', 'N/A').replace('_', ' ').title()}
  - {pattern.get('description', 'N/A')}

"""
        else:
            prompt += f"""## Candlestick Patterns Detected
No significant candlestick patterns detected in recent trading.

"""
        
        # Add overall signals summary
        if signals:
            prompt += f"""## Overall Technical Signals

- **Bullish Signals**: {signals.get('bullish_count', 0)}
- **Bearish Signals**: {signals.get('bearish_count', 0)}
- **Neutral Signals**: {signals.get('neutral_count', 0)}
- **Overall Rating**: **{signals.get('overall_rating', 'N/A').replace('_', ' ').upper()}**
- **Confidence Score**: {signals.get('confidence', 0):.2%}

"""
        
        prompt += f"""---

Based on the REAL technical indicators and price data above, please provide a comprehensive technical analysis addressing the user's task.

Your analysis should include:

1. **Trend Analysis**
   - Current trend direction (bullish/bearish/sideways)
   - Trend strength using ADX
   - EMA crossover signals and momentum

2. **Momentum Assessment**
   - RSI overbought/oversold levels
   - MACD momentum and divergence
   - Stochastics confirmation

3. **Volatility & Risk**
   - Bollinger Bands positioning
   - ATR volatility levels
   - Price extremes and reversals

4. **Pattern Recognition**
   - Candlestick patterns significance
   - Reversal or continuation signals
   - Pattern confirmation with indicators

5. **Trading Signals**
   - Entry/exit points based on indicators
   - Support and resistance levels
   - Risk/reward assessment

6. **Overall Recommendation**
   - Technical rating (buy/sell/hold)
   - Confidence level
   - Key risks and considerations

Be specific with the actual numbers from the data above. Explain why certain indicators support or contradict each other.
"""
        
        return prompt
