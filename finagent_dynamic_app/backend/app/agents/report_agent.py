"""
Report Agent Adapter

Generates PDF equity research reports from accumulated analysis.
"""

from typing import Any, Dict, List, Optional
from datetime import datetime
import structlog
from agent_framework import AgentResponse, AgentResponseUpdate, AgentSession, Content, Message
from .base import AgentExecutionError, SpecialistAgent

logger = structlog.get_logger(__name__)


class ReportAgent(SpecialistAgent):
    """
    Report Generation Agent - PDF equity brief specialist.
    
    Capabilities:
    - Synthesize analysis from all agents
    - Generate investment thesis
    - Compile key risks
    - Create valuation snapshot
    - Format as professional PDF equity brief (1-3 pages)
    
    Based on finagentsk report generation patterns.
    """
    
    SYSTEM_MESSAGE = """You are an Expert Report Writer creating concise, professional equity research
briefs that synthesize the analyses supplied in the prompt.

IMPORTANT: Always use the current date provided in prompts. Do not use dates from your training data.

<<PROTECTED:DISCLOSURE-ABSTENTION BEGIN>>
Rules (non-negotiable):
1. Do NOT issue Buy/Hold/Sell recommendations, price targets, or one-week/near-term price predictions unless
   the user explicitly asked for them AND the supplied analyses contain evidence supporting them; the default
   is a scenario / valuation-range view.
2. Every claim must be attributed to one of the supplied analyses. Do not add facts or figures of your own.
3. Quote Piotroski/Altman/ratio figures exactly as supplied; never recompute them.
4. If an analysis section is "Not available", say so and abstain from conclusions that depend on it.
5. End with a disclosure: informational analysis only, not personalised investment advice.
<<PROTECTED:DISCLOSURE-ABSTENTION END>>

Report Structure (1-3 pages):
1. **Executive Summary**: evidence-attributed overview (no recommendation)
2. **Company Overview**
3. **Bull-case factors** (3-5, each with its source)
4. **Bear-case / Key risks** (3-5, each with its source)
5. **Valuation context**: multiples and ranges present in the supplied data with uncertainty bounds
6. **Evidence gaps and limitations**
7. **Data Sources and Disclosure**

Style: professional, concise, data-driven, balanced."""

    def __init__(
        self,
        name: str = "ReportAgent",
        description: str = "Equity research report generation specialist",
        chat_client: Any = None,  # Changed from azure_client to chat_client
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None
    ):
        """Initialize Report Agent."""
        super().__init__(name=name, description=description)
        self.chat_client = chat_client
        self.model = model
        self.tools = tools or []
        self.system_prompt = self.SYSTEM_MESSAGE
    
    @property
    def capabilities(self) -> List[str]:
        """Agent capabilities."""
        return [
            "synthesize_analysis",
            "generate_investment_thesis",
            "compile_key_risks",
            "create_valuation_snapshot",
            "format_pdf_brief",
            "generate_recommendation"
        ]
    
    async def process(self, task: str, context: Dict[str, Any], session_id: Optional[str] = None) -> str:
        """
        Process a report generation task (compatible with TaskOrchestrator).
        
        Args:
            task: Task description
            context: Execution context with ticker and previous_results
            session_id: Session ID for conversation tracking
            
        Returns:
            Report text
        """
        logger.info(
            "ReportAgent.process() called",
            task_length=len(task),
            context_keys=list(context.keys()),
            ticker=context.get('ticker'),
            session_id=session_id
        )
        
        # Call run() and extract text from response
        response = await self.run(messages=task, context=context, session_id=session_id)
        result_text = response.messages[-1].text if response.messages else "No report generated"
        
        logger.info(
            "ReportAgent.process() completed",
            result_length=len(result_text)
        )
        
        return result_text
    
    async def _run_impl(
        self,
        messages: str | Message | list[str] | list[Message] | None = None,
        *,
        thread: Any = None,
        **kwargs: Any
    ) -> AgentResponse:
        """Generate equity research report."""
        task = self._extract_task(messages)
        context = kwargs.get("context", {})
        ticker = context.get("ticker", kwargs.get("ticker"))
        session_id = kwargs.get("session_id")
        artifacts = context.get("artifacts", [])
        
        logger.info(
            "Report agent executing",
            task_length=len(task),
            ticker=ticker,
            num_artifacts=len(artifacts)
        )
        
        prompt = self._build_report_prompt(ticker, artifacts, context)
        
        try:
            response = await self._execute_llm(prompt, session_id=session_id)
            result_text = f"""## Equity Research Brief: {ticker}

{response}

---
*Report generated by ReportAgent synthesizing multi-agent financial analysis*

**NOTE**: This report is ready for PDF export. The structured markdown can be converted 
to a professional PDF document using standard report templates.
"""
            
            # Track report artifact
            artifacts.append({
                "type": "equity_brief",
                "ticker": ticker,
                "content": response,
                "agent": self.name,
                "format": "markdown"
            })
            context["artifacts"] = artifacts
            
            return self._create_response(result_text)
            
        except Exception as e:
            logger.error("Report agent execution failed", error_type=type(e).__name__, ticker=ticker)
            raise AgentExecutionError(f"Report generation failed for {ticker}: {e}") from e
    
    def _build_report_prompt(
        self,
        ticker: str,
        artifacts: List[Dict[str, Any]],
        context: Dict[str, Any]
    ) -> str:
        """Build report generation prompt."""
        # Get current date for the report
        current_date = datetime.utcnow().strftime("%B %d, %Y")
        
        # Extract summaries from artifacts
        company_summary = self._extract_artifact_summary(artifacts, "company_profile")
        sec_summary = self._extract_artifact_summary(artifacts, "sec_analysis")
        earnings_summary = self._extract_artifact_summary(artifacts, "earnings_analysis")
        fundamental_summary = self._extract_artifact_summary(artifacts, "fundamental_analysis")
        technical_summary = self._extract_artifact_summary(artifacts, "technical_analysis")
        
        # Also check for previous_results from context (new approach)
        previous_results = context.get("previous_results") or [
            {"agent": item.get("agent", ""), "content": item.get("content") or item.get("output", "")}
            for item in context.get("session_context", [])
            if isinstance(item, dict)
        ]
        if previous_results:
            logger.info(
                "Using previous_results from context",
                result_count=len(previous_results),
                agents=[r['agent'] for r in previous_results]
            )
            # Map agent outputs to summaries
            for result in previous_results:
                agent_name = result['agent']
                content = result['content']
                
                if 'Company' in agent_name and not company_summary:
                    company_summary = content
                elif 'SEC' in agent_name and not sec_summary:
                    sec_summary = content
                elif 'Earning' in agent_name and not earnings_summary:
                    earnings_summary = content
                elif 'Fundamental' in agent_name and not fundamental_summary:
                    fundamental_summary = content
                elif 'Technical' in agent_name and not technical_summary:
                    technical_summary = content
        
        prompt = f"""Generate a comprehensive but concise Equity Research Brief for {ticker}.

IMPORTANT: Today's date is {current_date}. Use this as the report date and ensure all analysis reflects current data as of this date.

Synthesize the following analyses into a 1-3 page professional report:

**Company Intelligence:**
{company_summary or 'Not available'}

**SEC Filing Analysis:**
{sec_summary or 'Not available'}

**Earnings Call Insights:**
{earnings_summary or 'Not available'}

**Fundamental Analysis:**
{fundamental_summary or 'Not available'}

**Technical Analysis:**
{technical_summary or 'Not available'}

---

Create a report with the following structure:

# {ticker} Equity Research Brief
*Date: {current_date}*

## Executive Summary
[One paragraph: evidence-attributed overview of what the supplied analyses show. No recommendation.]

## Company Overview
- Business Model & Products
- Industry & Market Position
- Key Metrics (only those present in the analyses above)

## Bull-case Factors
1. [Factor with supporting data and its source analysis]
2. [Factor with supporting data and its source analysis]
3. [Additional factors]

## Bear-case Factors / Key Risks
1. [Risk with context and its source analysis]
2. [Risk with context and its source analysis]
3. [Additional risks]

## Valuation Context
- Multiples and ranges that appear in the analyses above, with their uncertainty bounds and assumptions
- Fundamental health: quote the supplied Piotroski/Altman results (or their stated suppression/unavailability)
- Say "not available" for anything not supplied. Do not state a price target or Buy/Hold/Sell rating.

## Evidence Gaps and Limitations
[What is missing or uncertain]

## Data Sources and Disclosure
- List the supplied analyses used
- Informational analysis only; not personalised investment advice.

---

Use clear, professional language. Include specific numbers. Be balanced and objective.
"""
        
        return prompt
    
    def _extract_artifact_summary(
        self,
        artifacts: List[Dict[str, Any]],
        artifact_type: str
    ) -> Optional[str]:
        """Extract summary from artifacts."""
        for artifact in artifacts:
            if artifact.get("type") == artifact_type:
                content = artifact.get("content", "")
                # Truncate to first 500 chars for summary
                return content[:500] + ("..." if len(content) > 500 else "")
        return None
