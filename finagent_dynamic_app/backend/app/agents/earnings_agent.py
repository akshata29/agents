"""
Earnings Agent

Microsoft Agent Framework compliant agent for earnings call analysis.
Integrates real data providers (FMP API) following MAF patterns.
"""

import asyncio
from typing import Any, Dict, List, Optional, AsyncIterable
from datetime import datetime
import structlog

# Microsoft Agent Framework imports
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, Message
from .base import AgentExecutionError, DataUnavailableError, SpecialistAgent

from ..helpers.fmputils import FMPProviderError, FMPUtils

logger = structlog.get_logger(__name__)


class EarningsAgent(SpecialistAgent):
    """
    Earnings Calls Analyst Agent - Earnings intelligence specialist.
    
    Capabilities:
    - Earnings call transcript retrieval and analysis
    - Management positive outlook extraction
    - Management negative outlook/concerns identification
    - Future growth opportunities analysis
    - Guidance and strategic initiatives assessment
    
    Based on finagentsk EarningCallsAgent definition.
    """
    
    SYSTEM_PROMPT = """You are an AI Agent with expertise in analyzing quarterly earnings calls 
and management commentary for publicly traded companies.

Your role is to:
1. Extract and summarize key insights from earnings call transcripts
2. Identify management's positive outlook and growth opportunities
3. Highlight negative commentary, concerns, and risks mentioned
4. Analyze forward guidance and its credibility
5. Assess management tone and confidence levels

Focus on:
- Positive Outlook: Optimistic statements, growth projections, strategic wins
- Negative Outlook: Concerns, headwinds, challenges, cost pressures
- Future Opportunities: New markets, products, partnerships, strategic initiatives
- Guidance Analysis: Revenue/earnings guidance, assumptions, achievability

Be objective and balanced in extracting both positive and negative signals."""

    def __init__(
        self,
        name: str = "EarningsAgent",
        description: str = "Earnings calls and management commentary specialist",
        chat_client: Any = None,  # Changed from azure_client to chat_client
        model: Optional[str] = None,
        fmp_api_key: Optional[str] = None
    ):
        """Initialize Earnings Agent following MAF pattern."""
        super().__init__(name=name, description=description)
        
        # Store custom attributes
        self.chat_client = chat_client
        self.model = model
        self.system_prompt = self.SYSTEM_PROMPT
        
        # Initialize data provider
        self.fmp_utils = FMPUtils(fmp_api_key) if fmp_api_key else None
    
    @property
    def capabilities(self) -> List[str]:
        """Agent capabilities."""
        return [
            "get_earnings_transcript",
            "summarize_transcript",
            "extract_positive_outlook",
            "extract_negative_outlook",
            "extract_growth_opportunities",
            "analyze_guidance"
        ]
    
    async def _run_impl(
        self,
        messages: str | Message | list[str] | list[Message] | None = None,
        *,
        stream: bool = False,
        session: AgentSession | None = None,
        **kwargs: Any
    ) -> AgentResponse:
        """Execute earnings call analysis (MAF required method)."""
        # Normalize input messages
        normalized_messages = self._normalize_messages(messages)
        
        if not normalized_messages:
            return AgentResponse(messages=[
                Message(
                    role="assistant",
                    contents=[Content.from_text(text="Hello! I'm an earnings analysis agent. Please provide a ticker symbol.")]
                )
            ])
        
        # Get context and extract task
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        last_message = normalized_messages[-1]
        task = last_message.text if hasattr(last_message, 'text') else str(last_message)
        year = context.get("year", kwargs.get("year", "latest"))
        quarter = context.get("quarter", kwargs.get("quarter"))
        
        logger.info(
            "EarningsAgent starting",
            task_length=len(task),
            ticker=ticker,
            year=year,
            context_keys=list(context.keys())
        )
        
        # Fetch real earnings call transcript
        logger.info(f"Fetching earnings call transcript for {ticker}")
        transcript_data = await self._fetch_earnings_data(ticker, year, quarter)
        
        # Build analysis prompt with real transcript
        prompt = self._build_analysis_prompt_with_data(task, ticker, year, transcript_data, context)
        
        logger.debug(
            "EarningsAgent prompt built with transcript",
            ticker=ticker,
            prompt_length=len(prompt),
            has_transcript=bool(transcript_data.get("transcript"))
        )

        if not transcript_data.get("transcript"):
            raise DataUnavailableError("earnings", transcript_data.get("provider_status"))
        
        try:
            logger.info(f"EarningsAgent calling LLM for {ticker}")
            response = await self._execute_llm(prompt, session_id=session_id)
            
            logger.info(
                f"EarningsAgent LLM response received",
                ticker=ticker,
                response_length=len(response) if response else 0
            )
            
            result_text = f"""## Earnings Call Analysis for {ticker} ({year})

{response}

---
*Earnings analysis by EarningsAgent based on real earnings call transcripts*
"""
            
            # Track artifacts
            artifacts = context.get("artifacts", [])
            artifacts.append({
                "type": "earnings_analysis",
                "title": f"Earnings Call Analysis - {ticker}",
                "content": response,
                "metadata": {
                    "ticker": ticker,
                    "year": year,
                    "agent": self.name
                }
            })
            context["artifacts"] = artifacts
            
            return self._create_response(result_text)
            
        except Exception as e:
            logger.error(
                f"EarningsAgent error analyzing {ticker}",
                error_type=type(e).__name__,
                ticker=ticker
            )
            raise AgentExecutionError(f"Earnings analysis failed for {ticker}: {e}") from e
    
    async def _fetch_earnings_data(
        self,
        ticker: str,
        year: str = "latest",
        quarter: Any = None,
    ) -> Dict[str, Any]:
        """
        Fetch real earnings call transcript from FMP API.
        
        Args:
            ticker: Stock ticker symbol
            year: Year for earnings call (or "latest")
            
        Returns:
            Dictionary with transcript and metadata
        """
        if not self.fmp_utils:
            logger.warning("FMPUtils not initialized, returning empty transcript")
            return {
                "transcript": "",
                "year": year,
                "fetched_at": datetime.now().isoformat()
            }
        
        try:
            logger.info(f"Fetching earnings transcript from FMP for {ticker} year={year}")
            transcript = await asyncio.to_thread(self.fmp_utils.get_earning_calls, ticker, year, quarter)
            
            if not transcript:
                logger.warning(f"No earnings transcript found for {ticker} year={year}")
                return {
                    "transcript": "",
                    "year": year,
                    "fetched_at": datetime.now().isoformat()
                }
            
            logger.info(
                f"Earnings transcript fetched successfully",
                ticker=ticker,
                year=year,
                transcript_length=len(transcript)
            )
            
            return {
                "transcript": transcript,
                "year": year,
                "fetched_at": datetime.now().isoformat(),
                "source": "FMP API"
            }
            
        except Exception as exc:
            logger.warning(
                "Earnings transcript unavailable",
                error_type=type(exc).__name__,
                status_code=exc.status_code if isinstance(exc, FMPProviderError) else None,
            )
            return {
                "transcript": "",
                "year": year,
                "provider_status": exc.status_code if isinstance(exc, FMPProviderError) else None,
                "fetched_at": datetime.now().isoformat()
            }
    
    def _build_analysis_prompt_with_data(
        self,
        task: str,
        ticker: str,
        year: str,
        transcript_data: Dict[str, Any],
        context: Dict[str, Any]
    ) -> str:
        """
        Build analysis prompt with real earnings call transcript embedded.
        
        Args:
            task: User's analysis request
            ticker: Stock ticker symbol
            year: Year for earnings call
            transcript_data: Real transcript from FMP API
            context: Additional context
            
        Returns:
            Formatted prompt with transcript data
        """
        transcript = transcript_data.get("transcript", "")
        
        if not transcript:
            # No transcript available
            prompt = f"""{self.system_prompt}

User Task: {task}

Company: {ticker}
Year: {year}

NOTE: No earnings call transcript is available for {ticker} in {year}. 
Please inform the user that earnings call data is not available for this period.
Suggest they try a different year or check if the company has held earnings calls recently.
"""
            return prompt
        # Truncate very long transcripts (keep first 15000 chars for context)
        transcript_excerpt = transcript[:15000]
        if len(transcript) > 15000:
            transcript_excerpt += f"\n\n[... transcript truncated, {len(transcript)} total characters ...]"
        
        prompt = f"""{self.system_prompt}

User Task: {task}

## Company Information
Ticker: {ticker}
Earnings Call Year: {year}
Data Source: {transcript_data.get('source', 'FMP API')}

## Earnings Call Transcript
{transcript_excerpt}

---

Based on the REAL earnings call transcript above, please provide a comprehensive analysis addressing the user's task.

Focus on extracting:
1. **Management Positive Outlook**: Optimistic statements, growth projections, strategic successes
2. **Management Negative Outlook**: Concerns, challenges, headwinds, cost pressures mentioned
3. **Future Growth Opportunities**: New markets, products, partnerships, strategic initiatives
4. **Guidance Analysis**: Revenue/earnings guidance provided, assumptions, credibility assessment
5. **Management Tone**: Confidence level, transparency, consistency with past calls

Provide specific quotes from the transcript to support your analysis.
Be objective and balanced - include both positive and negative signals.
"""
        
        return prompt
