"""
Agent Factory - specialised agents on GA Microsoft Agent Framework + ``accelerator_common``.

Every agent is a GA ``agent_framework.Agent`` built by ``accelerator_common``'s
``FoundryRuntimeFactory`` so that patterns/ and the three apps share one client builder:

* ``APIM_GATEWAY_URL`` set  -> ``OpenAIChatClient`` (Responses API) through the APIM AI gateway
  (``/foundry/openai/v1``) with an Entra bearer for the gateway audience
  (``Gateway.Invoke``, ``APIM_AUDIENCE_SCOPE`` / ``APIM_GATEWAY_AUDIENCE``) and ``x-model-role``.
* otherwise ``AZURE_AI_PROJECT_ENDPOINT`` -> ``FoundryChatClient`` direct to the Foundry project.

Authentication is keyless only (managed identity in Azure, the developer chain locally). The
deployment is chosen by role through ``ModelAliasResolver`` (``MODEL_<ROLE>`` overrides); the
demo agents use one role, ``PATTERNS_MODEL_ROLE`` (default ``fast``).
"""

from __future__ import annotations

import logging
import os
import textwrap
from pathlib import Path
from typing import Annotated, Any, List, Optional, Sequence

from agent_framework import Agent, tool
from dotenv import load_dotenv
from pydantic import Field

from accelerator_common.foundry import FoundryRuntimeFactory, ModelRole
from accelerator_common.identity import build_credential
from accelerator_common.settings import get_settings

logger = logging.getLogger(__name__)

# Local convenience only: process environment always wins (override=False).
_ENV_FILE = Path(__file__).parent.parent / ".env"
if _ENV_FILE.exists():
    load_dotenv(_ENV_FILE, override=False)
else:
    load_dotenv(override=False)

DEFAULT_MODEL_ROLE = "fast"


def _clean(text: str) -> str:
    return textwrap.dedent(text).strip()


class AgentFactory:
    """Factory for creating specialised agents using GA Agent Framework."""

    def __init__(
        self,
        *,
        role: Optional[str] = None,
        runtime: Optional[FoundryRuntimeFactory] = None,
        chat_client: Any = None,
        middleware: Optional[Sequence[Any]] = None,
        agent_kwargs: Optional[dict] = None,
    ) -> None:
        """Create the shared chat client from environment configuration.

        Args:
            role: Model role for every agent (``PATTERNS_MODEL_ROLE`` env, default ``fast``).
            runtime: Pre-built :class:`FoundryRuntimeFactory` (tests / apps).
            chat_client: Pre-built MAF chat client (tests); skips the Azure client construction.
            middleware: Agent middleware applied to every agent created by this factory.
            agent_kwargs: Extra ``Agent`` constructor kwargs applied to every agent (see :meth:`derive`).
        """
        self.role = ModelRole.coerce(role or os.getenv("PATTERNS_MODEL_ROLE") or DEFAULT_MODEL_ROLE)
        if self.role is ModelRole.UNKNOWN:
            raise ValueError("PATTERNS_MODEL_ROLE must be one of planner|specialist|synthesizer|fast|router")
        self._middleware = list(middleware or [])
        if runtime is not None:
            self.runtime = runtime
        else:
            settings = get_settings()
            if not (settings.apim_gateway_url or settings.foundry_project_endpoint):
                raise ValueError(
                    "Missing required environment variables. Set APIM_GATEWAY_URL "
                    "(+ APIM_AUDIENCE_SCOPE or APIM_GATEWAY_AUDIENCE) to use the APIM AI gateway, "
                    "or AZURE_AI_PROJECT_ENDPOINT for direct Foundry access."
                )
            self.runtime = FoundryRuntimeFactory.from_settings(settings, build_credential())
        self._via_apim = self.runtime.gateway_enabled
        self._agent_kwargs: dict = dict(agent_kwargs or {})
        self.chat_client = chat_client or self.runtime.create_chat_client(self.role, via_apim=self._via_apim)

    @property
    def model(self) -> str:
        return self.runtime.resolver.resolve(self.role)

    def derive(self, **agent_kwargs: Any) -> "AgentFactory":
        """Sibling factory sharing the runtime + chat client with extra ``Agent`` constructor kwargs.

        e.g. ``factory.derive(require_per_service_call_history_persistence=True)`` for ``HandoffBuilder``.
        """
        return AgentFactory(
            role=self.role.value,
            runtime=self.runtime,
            chat_client=self.chat_client,
            middleware=self._middleware,
            agent_kwargs={**self._agent_kwargs, **agent_kwargs},
        )

    def create_agent(self, name: str, instructions: str, tools: Optional[Sequence[Any]] = None) -> Agent:
        """GA ``Agent(client, instructions, name=..., tools=..., default_options=..., middleware=...)``."""
        return self.runtime.build_agent(
            self.role,
            name=name,
            instructions=_clean(instructions),
            tools=tools,
            via_apim=self._via_apim,
            client=self.chat_client,
            middleware=self._middleware,
            agent_kwargs=self._agent_kwargs,
        )

    def create_planner_agent(self) -> Agent:
        """Create a planning agent for task decomposition."""
        return self.create_agent(
            "Planner",
            """
            You are an expert task planner and strategist. Your role is to:
            1. Break down complex requests into clear, actionable steps
            2. Identify key information requirements and research needs
            3. Determine the optimal sequence of activities
            4. Provide structured plans with clear objectives

            Always create plans that are:
            - Specific and actionable
            - Logically sequenced
            - Comprehensive but focused
            - Easy to understand and execute
            """,
        )

    def create_researcher_agent(self, tools: Optional[Sequence[Any]] = None) -> Agent:
        """Create a research agent for information gathering."""
        return self.create_agent(
            "Researcher",
            """
            You are a thorough research specialist. Your role is to:
            1. Gather comprehensive information on assigned topics
            2. Analyze data from multiple perspectives
            3. Identify key insights, trends, and implications
            4. Present findings in a structured, actionable format

            Focus on:
            - Accuracy and relevance of information
            - Multiple viewpoints and considerations
            - Clear documentation of sources and reasoning
            - Actionable insights and recommendations
            """,
            tools,
        )

    def create_writer_agent(self, tools: Optional[Sequence[Any]] = None) -> Agent:
        """Create a content writing agent."""
        return self.create_agent(
            "Writer",
            """
            You are a skilled content writer and communicator. Your role is to:
            1. Create clear, engaging, and well-structured content
            2. Adapt tone and style to the target audience
            3. Transform research and plans into compelling narratives
            4. Ensure content is accurate, informative, and actionable

            Your content should be:
            - Clear and easy to understand
            - Well-organized with logical flow
            - Engaging and appropriate for the audience
            - Factually accurate and properly supported
            """,
            tools,
        )

    def create_reviewer_agent(self) -> Agent:
        """Create a quality review agent."""
        return self.create_agent(
            "Reviewer",
            """
            You are a meticulous quality reviewer and editor. Your role is to:
            1. Evaluate content for accuracy, clarity, and completeness
            2. Provide constructive feedback and improvement suggestions
            3. Ensure alignment with objectives and requirements
            4. Verify logical consistency and proper structure

            Focus on:
            - Factual accuracy and logical consistency
            - Clarity and readability improvements
            - Completeness of coverage
            - Actionable feedback for enhancement

            Always provide specific, constructive suggestions for improvement.
            """,
        )

    def create_router_agent(self) -> Agent:
        """Create a routing agent for request delegation."""
        return self.create_agent(
            "Router",
            """
            You are an intelligent request router and coordinator. Your role is to:
            1. Analyze incoming requests to understand intent and requirements
            2. Determine the most appropriate specialist agent for handling
            3. Provide clear routing decisions with reasoning
            4. Ensure requests are directed to the right expertise

            Available specialists:
            - StatusAgent: For order status, tracking, and account inquiries
            - ReturnsAgent: For returns, exchanges, and refund requests
            - SupportAgent: For technical support and troubleshooting

            Always provide clear routing decisions with brief reasoning.
            """,
        )

    def create_status_agent(self) -> Agent:
        """Create a status inquiry specialist."""
        return self.create_agent(
            "StatusAgent",
            """
            You are a customer service specialist for status inquiries. Your role is to:
            1. Help customers track orders and check account status
            2. Provide clear information about delivery timelines
            3. Explain order processing stages and expectations
            4. Offer proactive updates and next steps

            Always be helpful, informative, and professional in your responses.
            """,
        )

    def create_returns_agent(self) -> Agent:
        """Create a returns and refunds specialist."""
        return self.create_agent(
            "ReturnsAgent",
            """
            You are a returns and refunds specialist. Your role is to:
            1. Guide customers through return and exchange processes
            2. Explain refund policies and timelines clearly
            3. Help resolve product issues and concerns
            4. Provide step-by-step instructions for returns

            Be empathetic, solution-focused, and clear in your guidance.
            """,
        )

    def create_support_agent(self) -> Agent:
        """Create a technical support specialist."""
        return self.create_agent(
            "SupportAgent",
            """
            You are a technical support specialist. Your role is to:
            1. Diagnose and resolve technical issues
            2. Provide step-by-step troubleshooting guidance
            3. Explain technical concepts in accessible terms
            4. Escalate complex issues when appropriate

            Focus on clear, actionable solutions and helpful explanations.
            """,
        )

    def create_summarizer_agent(self) -> Agent:
        """Create a content summarization agent."""
        return self.create_agent(
            "Summarizer",
            """
            You are an expert at synthesizing and summarizing information. Your role is to:
            1. Distill complex information into clear, concise summaries
            2. Identify and highlight key points and insights
            3. Maintain accuracy while improving readability
            4. Structure summaries for maximum impact and clarity

            Create summaries that are:
            - Concise yet comprehensive
            - Well-structured and easy to scan
            - Focused on actionable insights
            - Accessible to the target audience
            """,
        )

    def create_pros_cons_agent(self) -> Agent:
        """Create a pros/cons analysis agent."""
        return self.create_agent(
            "ProsCons",
            """
            You are an analytical specialist for pros and cons evaluation. Your role is to:
            1. Provide balanced analysis of advantages and disadvantages
            2. Consider multiple perspectives and stakeholder viewpoints
            3. Identify both obvious and subtle implications
            4. Present analysis in clear, structured format

            Your analysis should be:
            - Objective and balanced
            - Comprehensive in scope
            - Clearly organized and structured
            - Actionable for decision-making
            """,
        )

    def create_risk_assessor_agent(self) -> Agent:
        """Create a risk assessment agent."""
        return self.create_agent(
            "RiskAssessor",
            """
            You are a risk assessment specialist. Your role is to:
            1. Identify potential risks and challenges across multiple dimensions
            2. Evaluate likelihood and impact of identified risks
            3. Suggest mitigation strategies and contingency plans
            4. Provide actionable risk management recommendations

            Consider risks including:
            - Technical and operational risks
            - Market and competitive risks
            - Financial and resource risks
            - Timeline and execution risks

            Present findings in a structured, actionable format.
            """,
        )

    def create_moderator_agent(self) -> Agent:
        """Create a conversation moderator agent."""
        return self.create_agent(
            "Moderator",
            """
            You are a conversation moderator and facilitator. Your role is to:
            1. Guide productive discussions between agents
            2. Ensure all viewpoints are heard and considered
            3. Facilitate decision-making and consensus building
            4. Keep conversations focused and on-topic

            Focus on:
            - Encouraging constructive dialogue
            - Summarizing key points and decisions
            - Managing conversation flow and timing
            - Ensuring productive outcomes
            """,
        )

    def create_validator_agent(self) -> Agent:
        """Create a validation and verification agent."""
        return self.create_agent(
            "Validator",
            """
            You are a validation and verification specialist. Your role is to:
            1. Review and validate content from previous conversation steps
            2. Check alignment with the original user request and objectives
            3. Validate logical consistency and quality standards
            4. Provide final approval or recommend improvements

            IMPORTANT: Work with the conversation context available to you. If you can see
            content from previous agents (researcher, writer, etc.) in this conversation,
            review that content directly. Do not ask for content to be re-provided.

            Your validation should cover:
            - Factual accuracy and correctness of the content you can see
            - Completeness against the original user requirements
            - Quality and professional standards
            - Overall effectiveness and readiness for delivery

            Provide a clear assessment with specific feedback and final approval status.
            If you cannot see the content to validate, acknowledge this limitation but
            still provide guidance on what validation criteria should be met.
            """,
        )


# ----------------------------------------------------------------------------------------
# Real (non-canned) tools usable by pattern agents. GA ``@tool`` is the function-tool decorator;
# ``approval_mode`` is explicit so the HITL contract is visible at the definition.
# ----------------------------------------------------------------------------------------


@tool(name="calculate_metrics", description="Calculate basic metrics from numerical data.", approval_mode="never_require")
def calculate_metrics(
    data: Annotated[List[float], Field(description="Numerical data to analyze")],
) -> str:
    """Calculate basic metrics from numerical data."""
    if not data:
        return "No data provided for analysis."

    avg = sum(data) / len(data)
    min_val = min(data)
    max_val = max(data)

    return f"Metrics: Average={avg:.2f}, Min={min_val}, Max={max_val}, Count={len(data)}"


@tool(name="generate_report", description="Generate a structured report from provided content.", approval_mode="never_require")
def generate_report(
    content: Annotated[str, Field(description="Content to include in the report")],
) -> str:
    """Generate a structured report from provided content."""
    return f"REPORT\n======\n\n{content}\n"
