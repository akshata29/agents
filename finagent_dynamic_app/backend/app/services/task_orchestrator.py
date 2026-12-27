"""Task orchestrator service for the financial research application."""

import asyncio
import hmac
import json
import os
import re
import uuid
from contextlib import AsyncExitStack
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence
from weakref import WeakValueDictionary

import structlog
from accelerator_common.hitl.approvals import ApprovalActor
from accelerator_common.hitl.run_lock import WorkflowLease
from accelerator_common.hitl.workflow import DurableApprovalWorkflow
from accelerator_common.iq.m365_copilot_retrieval import approved_documents_configured
from accelerator_common.persistence.checkpoint_store import checkpoint_backend_from_environment
from accelerator_common.settings.feature_flags import load_feature_flags

from ..maf import (
    MAFAgentFactory,
    MAFDynamicPlanner,
    MAFOrchestrator,
    PlanParsingError,
    PlanStep,
)
from agent_framework import Agent, Message
from agent_framework.observability import get_tracer
from opentelemetry.trace import SpanKind

from ..agents import (
    CompanyAgent,
    EarningsAgent,
    ForecasterAgent,
    FundamentalsAgent,
    ReportAgent,
    SECAgent,
    SummarizerAgent,
    TechnicalsAgent,
)
from ..agents.base import DataUnavailableError
from ..maf.step_graph import run_approved_step

from ..models.task_models import (
    InputTask,
    Plan,
    Step,
    AgentMessage,
    HumanFeedback,
    PlanApprovalFeedback,
    Session,
    StepStatus,
    PlanStatus,
    AgentType,
    DataType,
    HumanFeedbackStatus,
    PlanWithSteps,
    ActionRequest,
    ActionResponse,
    plan_approval_digest,
)
from ..persistence.finagent_state_repository import FinAgentStateRepository
from ..infra.settings import Settings, load_iq_flags_environment
from ..agents.tool_parameters import validate_tool_parameters

logger = structlog.get_logger(__name__)


def _contains_assertion(value: Any, assertion: str) -> bool:
    if isinstance(value, str):
        return assertion in value
    if isinstance(value, dict):
        return any(
            _contains_assertion(key, assertion) or _contains_assertion(item, assertion)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_assertion(item, assertion) for item in value)
    return False


_STEP_CONTEXT_PARAMETERS = frozenset(
    {
        "ticker", "year", "report_type", "quarter", "years", "days", "period", "interval",
        "recommendation_type", "summary_type", "persona",
        "iq_topic", "work_path", "iq_question",
    }
)
_IQ_CAPABILITIES = {
    "iq_foundry_filings": (
        AgentType.SEC, "IQ_FOUNDRY_ENABLED",
        "Retrieve authorized filings; specify ticker and iq_topic (risk_factors or business_overview)",
    ),
    "iq_web_news": (AgentType.COMPANY, "IQ_WEB_ENABLED", "Retrieve public news for the reviewed ticker"),
    "iq_work_read": (
        AgentType.COMPANY, "IQ_WORK_ENABLED",
        "Read the approved Graph file work_path using MCP fetch/fetch_blob; this is not native Work IQ retrieval",
    ),
    "iq_work_retrieve": (
        AgentType.COMPANY, "IQ_WORK_ENABLED",
        "Use native Work IQ preview retrieve for the explicitly approved SharePoint work_path and iq_question",
    ),
    "iq_m365_retrieve": (
        AgentType.COMPANY, "IQ_WORK_ENABLED",
        "Use Microsoft 365 Copilot Retrieval for the explicitly approved SharePoint folder and iq_question",
    ),
    "iq_fabric_query": (
        AgentType.FUNDAMENTALS, "IQ_FABRIC_ENABLED",
        "Query the approved Fabric data agent for the reviewed iq_question",
    ),
}
_FINANCIAL_RATIOS = re.compile(r"\bfinancial\s+ratios?\b", re.IGNORECASE)
_NEGATED_FINANCIAL_RATIOS = re.compile(
    r"\b(?:no|not(?!\s+only\b)|never|without|exclude|omit|skip|avoid)\b"
    r"(?:(?![.;!?\n]|\b(?:but|however|instead)\b).){0,48}?\bfinancial\s+ratios?\b",
    re.IGNORECASE,
)


def _requests_financial_ratios(objective: str) -> bool:
    negated = [match.span() for match in _NEGATED_FINANCIAL_RATIOS.finditer(objective)]
    return any(
        not any(start <= match.start() < end for start, end in negated)
        for match in _FINANCIAL_RATIOS.finditer(objective)
    )


class StepAlreadyDecidedError(ValueError):
    """A terminal or currently executing step cannot be approved again."""


class ApprovalMismatchError(ValueError):
    """The decision does not match the currently persisted step."""


class PlanIntegrityError(RuntimeError):
    """A plan's persisted step set is incomplete or inconsistent."""


class PlanCoverageError(PlanParsingError):
    """A planner draft omitted an explicitly requested financial capability."""


class TaskOrchestrator:
    """Coordinates planning and execution using Microsoft Agent Framework components."""

    def __init__(
        self,
        settings: Settings,
        cosmos_store: Optional[FinAgentStateRepository] = None,
        approval_workflow: Optional[DurableApprovalWorkflow] = None,
    ):
        self.settings = settings

        self.agent_factory = MAFAgentFactory(self.settings)
        self.planning_agent: Optional[Agent] = None
        self.orchestrator = MAFOrchestrator()
        self._tracer = get_tracer()

        self.cosmos = cosmos_store
        self.approval_workflow = approval_workflow
        self.registered_agents: Dict[str, object] = {}
        self._approval_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

        self.available_agents = self._get_available_agents()

        logger.info(
            "TaskOrchestrator initialized",
            available_agents=list(self.available_agents.keys()),
        )

    async def initialize(self) -> None:
        logger.info("Initializing TaskOrchestrator")

        if self.cosmos is None:
            self.cosmos = FinAgentStateRepository(
                endpoint=self.settings.COSMOSDB_ENDPOINT,
                database_name=self.settings.COSMOSDB_DATABASE,
                container_name=self.settings.COSMOSDB_CONTAINER,
                tenant_id=self.settings.azure_tenant_id,
                client_id=self.settings.azure_client_id,
                state_container_name=self.settings.accelerator_state_container,
            )

        await self.cosmos.initialize()
        if self.approval_workflow is None:
            self.approval_workflow = DurableApprovalWorkflow(
                self.cosmos._store, checkpoint_backend=checkpoint_backend_from_environment(os.environ)
            )
        await self.agent_factory.prepare()

        if self.planning_agent is None:
            self.planning_agent = self.agent_factory.create_chat_agent(
                agent_type="planner",
                name="financial_planner",
            )
        else:
            logger.debug("Planning agent already initialised")

        self._register_agents()

        logger.info("TaskOrchestrator initialization complete")

    async def shutdown(self) -> None:
        logger.info("Shutting down TaskOrchestrator")

        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.agent_factory.close)
            if self.cosmos:
                cleanup.push_async_callback(self.cosmos.close)

        logger.info("TaskOrchestrator shutdown complete")

    def _register_agents(self) -> None:
        """Instantiate and register financial domain agents with the orchestrator."""
        if self.registered_agents:
            logger.debug("Agents already registered", agents=list(self.registered_agents))
            return

        if not self.planning_agent:
            raise RuntimeError("Planning agent not initialised")

        agents: Dict[str, object] = {
            AgentType.COMPANY.value: CompanyAgent(
                name=AgentType.COMPANY.value,
                chat_client=self.agent_factory.get_agent_client("company"),
                model=self.agent_factory.get_agent_model("company"),
                fmp_api_key=self.settings.FMP_API_KEY,
                mcp_server_url=self.settings.YAHOO_FINANCE_MCP_URL,
                mcp_api_key=self.settings.mcp_api_key.get_secret_value() if self.settings.mcp_api_key else None,
            ),
            AgentType.SEC.value: SECAgent(
                name=AgentType.SEC.value,
                chat_client=self.agent_factory.get_agent_client("sec"),
                model=self.agent_factory.get_agent_model("sec"),
                fmp_api_key=self.settings.FMP_API_KEY,
            ),
            AgentType.EARNINGS.value: EarningsAgent(
                name=AgentType.EARNINGS.value,
                chat_client=self.agent_factory.get_agent_client("earnings"),
                model=self.agent_factory.get_agent_model("earnings"),
                fmp_api_key=self.settings.FMP_API_KEY,
            ),
            AgentType.FUNDAMENTALS.value: FundamentalsAgent(
                name=AgentType.FUNDAMENTALS.value,
                chat_client=self.agent_factory.get_agent_client("fundamentals"),
                model=self.agent_factory.get_agent_model("fundamentals"),
                fmp_api_key=self.settings.FMP_API_KEY,
            ),
            AgentType.TECHNICALS.value: TechnicalsAgent(
                name=AgentType.TECHNICALS.value,
                chat_client=self.agent_factory.get_agent_client("technicals"),
                model=self.agent_factory.get_agent_model("technicals"),
            ),
            AgentType.FORECASTER.value: ForecasterAgent(
                name=AgentType.FORECASTER.value,
                chat_client=self.agent_factory.get_agent_client("forecaster"),
                model=self.agent_factory.get_agent_model("forecaster"),
            ),
            AgentType.SUMMARIZER.value: SummarizerAgent(
                name=AgentType.SUMMARIZER.value,
                chat_client=self.agent_factory.get_agent_client("summarizer"),
                model=self.agent_factory.get_agent_model("summarizer"),
            ),
            AgentType.REPORT.value: ReportAgent(
                name=AgentType.REPORT.value,
                chat_client=self.agent_factory.get_agent_client("report"),
                model=self.agent_factory.get_agent_model("report"),
            ),
        }

        self.orchestrator.register_agent(self.planning_agent.name, self.planning_agent)
        logger.info("Registered planning agent", agent_name=self.planning_agent.name)

        for agent_name, agent_instance in agents.items():
            self.orchestrator.register_agent(agent_name, agent_instance)
            self.registered_agents[agent_name] = agent_instance
            logger.info(
                "Registered financial agent",
                agent=agent_name,
                agent_class=type(agent_instance).__name__,
            )


    async def create_plan_from_objective(
        self,
        input_task: InputTask
    ) -> PlanWithSteps:
        """
        Create execution plan from user objective using the native MAF planner.
        
        Args:
            input_task: User's input task with objective and context
            
        Returns:
            PlanWithSteps: Created plan with steps, stored in CosmosDB
        """
        logger.info(
            "Creating plan from objective",
            objective_length=len(input_task.description),
            session_id=input_task.session_id
        )

        if not self.planning_agent:
            raise RuntimeError("Planning agent not initialised; call initialize() before creating plans.")

        try:
            session_id = f"session-{uuid.uuid4().hex}"
            user_id = input_task.user_id or "default-user"

            extracted_ticker = (
                await self._extract_ticker_from_text(input_task.description) if not input_task.ticker else None
            )
            ticker = input_task.ticker or extracted_ticker

            logger.info(
                "Ticker extraction",
                input_ticker=input_task.ticker,
                extracted_ticker=extracted_ticker,
                final_ticker=ticker,
            )

            session_metadata = {"objective": input_task.description[:200]}
            if ticker:
                session_metadata["ticker"] = ticker

            session = Session(
                id=session_id,
                session_id=session_id,
                user_id=user_id,
                created_at=datetime.utcnow(),
                metadata=session_metadata,
            )
            await self.cosmos.create_session(session)
            logger.info("Created new session for research task", session_id=session_id, ticker=ticker)

            planning_rules = self._compose_planning_rules(input_task.description)
            planner = MAFDynamicPlanner(self.planning_agent, planning_rules=planning_rules)

            summary_type = input_task.depth or "executive"
            persona = "investment"
            plan_id = str(uuid.uuid4())
            staged: tuple[Plan, List[Step]] | None = None

            async def produce_plan() -> str:
                nonlocal staged
                repair_hint = ""
                for attempt in range(2):
                    selected_planner = planner if attempt == 0 else MAFDynamicPlanner(
                        self.planning_agent,
                        planning_rules=planning_rules + repair_hint,
                    )
                    try:
                        plan_steps = await selected_planner.generate_plan(
                            objective=input_task.description,
                            files_info=[],
                            summary_type=summary_type,
                            persona=persona,
                            ticker=ticker,
                        )
                        if not plan_steps:
                            raise PlanParsingError("Planner returned no actionable steps")
                        plan, steps = self._convert_plan_steps_to_models(
                            plan_steps,
                            input_task=input_task,
                            session_id=session_id,
                            user_id=user_id,
                            ticker=ticker,
                            plan_id=plan_id,
                        )
                        break
                    except PlanCoverageError:
                        if attempt:
                            raise
                        repair_hint = (
                            "\nThe previous draft omitted explicitly requested financial ratios. "
                            "Include a step using Fundamentals_Agent financial_ratios or Company_Agent "
                            "get_financial_metrics, and retain every other requested task."
                        )
                        logger.warning("Planner omitted requested financial ratios; requesting one revised draft")
                    except PlanParsingError as parse_error:
                        logger.error(
                            "Planner returned unparsable response",
                            error_type=type(parse_error).__name__,
                            objective_length=len(input_task.description),
                        )
                        if attempt:
                            raise
                        repair_hint = (
                            "\nThe previous draft could not be validated. Return only complete Step lines "
                            "in the exact required format, with valid agents, tools, parameters and dependencies "
                            "from the catalog above. Do not add a preface, code fences, or commentary."
                        )
                for step in steps:
                    await self.cosmos.add_step(step)
                await self.prepare_approval_gates(plan, steps, include_plan=False)
                staged = plan, steps
                return plan_approval_digest(plan, steps)

            if self.settings.require_plan_approval:
                await self._approval_service().prepare_initial_plan(
                    run_id=plan_id, session_id=session_id, produce=produce_plan
                )
            else:
                await produce_plan()
            if staged is None:
                raise PlanIntegrityError("Planner did not produce a complete plan")
            plan, steps = staged
            await self.cosmos.add_plan(plan)

            logger.info(
                "Plan created and stored",
                plan_id=plan.id,
                steps_count=len(steps),
                session_id=plan.session_id
            )

            # Create PlanWithSteps for API response
            plan_with_steps = PlanWithSteps(
                id=plan.id,
                session_id=plan.session_id,
                user_id=plan.user_id,
                initial_goal=plan.initial_goal,
                summary=plan.summary,
                overall_status=plan.overall_status,
                revision=plan.revision,
                human_clarification_request=plan.human_clarification_request,
                human_clarification_response=plan.human_clarification_response,
                total_steps=plan.total_steps,
                completed_steps=plan.completed_steps,
                failed_steps=plan.failed_steps,
                timestamp=plan.timestamp,
                ticker=plan.ticker,
                scope=plan.scope,
                steps=steps,
                plan_approved=not self.settings.require_plan_approval,
                steps_requiring_approval=sum(1 for s in steps if s.human_approval_status == HumanFeedbackStatus.REQUESTED)
            )

            return plan_with_steps

        except Exception as e:
            logger.error(
                "Failed to create plan",
                error_type=type(e).__name__,
                objective_length=len(input_task.description),
            )
            raise

    async def _persist_new_plan(self, plan: Plan, steps: List[Step]) -> None:
        """Publish the plan only after every step has been written successfully."""
        for step in steps:
            await self.cosmos.add_step(step)
        await self.prepare_approval_gates(plan, steps)
        await self.cosmos.add_plan(plan)

    async def prepare_approval_gates(
        self, plan: Plan, steps: List[Step], *, include_plan: bool = True
    ) -> None:
        """Persist pending plan and step requests before publishing their reviewed state."""
        service = self._approval_service()
        gates = []
        if self.settings.require_plan_approval and include_plan:
            gates.append(("plan_approval", plan.id, plan_approval_digest(plan, steps)))
        gates.extend(
            ("step_approval", step.id, step.approval_hash)
            for step in steps
            if step.status in {StepStatus.PLANNED, StepStatus.AWAITING_FEEDBACK, StepStatus.ACTION_REQUESTED}
        )
        for kind, target, payload_sha256 in gates:
            binding = {
                "run_id": plan.id,
                "session_id": plan.session_id,
                "kind": kind,
                "target": target,
                "payload_sha256": payload_sha256,
            }
            if await service.get_record(**binding) is None:
                await service.prepare(**binding)

    def _approval_service(self) -> DurableApprovalWorkflow:
        if self.approval_workflow is None:
            raise RuntimeError("Durable approval storage is not initialized")
        return self.approval_workflow

    def lock_plan(self, plan_id: str) -> WorkflowLease:
        return WorkflowLease(self._approval_service().store, plan_id)

    @staticmethod
    def _check_actor(actor: ApprovalActor | None, user_id: str) -> None:
        if actor is None or actor.identity_assurance != "backend_validated_jwt" or actor.oid != user_id:
            logger.warning("hitl.approval.session_mismatch")
            raise ApprovalMismatchError("Approval identity does not match the plan owner")

    async def _plan_approval_record(self, plan: Plan, steps: List[Step]):
        return await self._approval_service().get_record(
            run_id=plan.id,
            session_id=plan.session_id,
            kind="plan_approval",
            target=plan.id,
            payload_sha256=plan_approval_digest(plan, steps),
        )

    async def handle_plan_approval(
        self, feedback: PlanApprovalFeedback, *, actor: ApprovalActor
    ) -> PlanWithSteps:
        """Record one decision for the exact persisted plan before any step runs."""
        async with self.lock_plan(feedback.plan_id) as lease:
            plan = await self.cosmos.get_plan(feedback.plan_id, feedback.session_id)
            steps = await self.cosmos.get_steps_by_plan(feedback.plan_id, feedback.session_id)
            if not plan or plan.session_id != feedback.session_id or len(steps) != plan.total_steps:
                raise PlanIntegrityError("Persisted plan has an incomplete step set")
            self._check_actor(actor, plan.user_id)
            if plan.overall_status != PlanStatus.IN_PROGRESS:
                raise StepAlreadyDecidedError("Plan is not awaiting approval")
            if any(step.status == StepStatus.EXECUTING for step in steps):
                raise StepAlreadyDecidedError("A step is executing or requires recovery review")
            digest = plan_approval_digest(plan, steps)
            if (
                len(feedback.approval_hash) != 64
                or not all(char in "0123456789abcdef" for char in feedback.approval_hash)
                or not hmac.compare_digest(feedback.approval_hash, digest)
            ):
                logger.warning("hitl.approval.session_mismatch")
                raise ApprovalMismatchError("Plan changed; refresh and review it again")
            await lease.begin(
                "plan_approval",
                session_id=plan.session_id,
                target_id=plan.id,
                payload_sha256=digest,
            )
            await self._approval_service().decide(
                run_id=plan.id,
                session_id=plan.session_id,
                kind="plan_approval",
                target=plan.id,
                payload_sha256=digest,
                approved=feedback.approved,
                actor=actor,
            )
            if not feedback.approved:
                plan.overall_status = PlanStatus.CANCELLED
                await self.cosmos.update_plan(plan)
            await lease.advance("persisted")
            lease.unsafe = False
        result = await self.get_plan_with_steps(feedback.plan_id, feedback.session_id)
        if result is None:
            raise PlanIntegrityError("Persisted plan disappeared after approval")
        return result

    def _compose_planning_rules(self, objective: str) -> str:
        """Build the instruction block fed into the native planner."""
        agent_sections = []
        for agent_name, agent_info in self.available_agents.items():
            tools_desc = "\n    ".join(agent_info.get("tools_detailed", agent_info.get("tools", [])))
            agent_sections.append(
                f"- {agent_name}:\n    Description: {agent_info['description']}\n    Tools:\n    {tools_desc}"
            )

        objective_lower = objective.lower()

        if (
            _requests_financial_ratios(objective)
            and "company profile" in objective_lower
            and any(term in objective_lower for term in ("report", "brief", "synthes"))
        ):
            step_guidance = (
                "Cover the explicitly requested company profile, financial ratios, and report as distinct "
                "focused steps; preserve dependencies and do not omit a requested task."
            )
        elif any(
            keyword in objective_lower
            for keyword in ["stock quote", "current price", "get quote", "stock price"]
        ) and not any(keyword in objective_lower for keyword in ["forecast", "predict"]):
            step_guidance = "Create ONLY 1 step to retrieve the requested stock price information."
        elif any(
            keyword in objective_lower
            for keyword in [
                "comprehensive",
                "full analysis",
                "detailed analysis",
                "deep research",
                "complete analysis",
            ]
        ):
            step_guidance = (
                "Create 5-8 steps for thorough analysis across multiple dimensions "
                "(data gathering, analysis, synthesis)."
            )
        elif any(
            keyword in objective_lower
            for keyword in ["predict", "forecast", "stock movement", "price prediction"]
        ):
            step_guidance = (
                "Create 2-4 steps: gather required data (news/financials/etc) and then "
                "perform the requested prediction/forecast."
            )
        elif "news" in objective_lower and any(
            keyword in objective_lower for keyword in ["sentiment", "summary", "analyze"]
        ):
            step_guidance = "Create 2 steps: (1) get news, (2) analyze or summarize as requested."
        elif any(
            keyword in objective_lower
            for keyword in [
                "get news",
                "get recommendation",
                "get financial",
                "company profile",
                "company info",
            ]
        ) and objective_lower.count("get") == 1:
            step_guidance = "Create ONLY 1-2 steps to retrieve the requested information."
        else:
            step_guidance = (
                "Create 2-3 focused steps that directly address the objective without "
                "adding unrequested analysis."
            )

        planning_rules = f"""
Financial Planning Rules:
1. {step_guidance}
2. Each step MUST specify the precise agent and the tool/function to invoke.
3. ONLY include steps that are explicitly required or clearly implied by the objective.
4. Use `Parameters: {{dependencies: [step_numbers]}}` for any step that relies on prior results.
5. Do NOT add comprehensive analysis unless the objective explicitly requests it.
6. Preserve explicitly requested ticker, fiscal year, report type, quarter, and analysis horizon in
   `Parameters` using ticker, year, report_type, quarter, years, days, period, interval, and
   recommendation_type when applicable.
7. For an explicitly requested IQ tool, include its reviewed `iq_topic`, `work_path`, or `iq_question`
   parameters when required. `iq_question` must be exactly one of `summarize`, `key_risks`, or
   `financial_metrics`, never free text. Never invent a work_path; it must appear exactly in the user's objective.
   `iq_work_retrieve` is native Work IQ preview retrieval; `iq_m365_retrieve` is Microsoft 365
   Copilot Retrieval. Neither is the Graph fetch/fetch_blob file-read tool.

Available Agents and Tools:
{chr(10).join(agent_sections)}

Formatting Requirements:
- Format every line exactly as: `Step N: <action>. Agent: <Agent_Name>. Tool: <tool_name>.`
- Include optional `Parameters: {{dependencies: [1,2], notes: "..."}}` only when needed.
- Use the exact Agent values shown above (e.g., Company_Agent, SEC_Agent).
- Keep the plan concise and strictly aligned to the user's request.
"""

        return planning_rules

    def _convert_plan_steps_to_models(
        self,
        plan_steps: List[PlanStep],
        *,
        input_task: InputTask,
        session_id: str,
        user_id: str,
        ticker: Optional[str],
        plan_id: Optional[str] = None,
    ) -> tuple[Plan, List[Step]]:
        """Convert parsed ``PlanStep`` objects into persisted Plan/Steps."""

        self._validate_plan_steps(plan_steps)
        if _requests_financial_ratios(input_task.description) and not any(
            step.tool in {"financial_ratios", "get_financial_metrics"} for step in plan_steps
        ):
            raise PlanCoverageError("Planner omitted explicitly requested financial ratios")
        plan_id = plan_id or str(uuid.uuid4())
        order_to_step_id: Dict[int, str] = {}
        pending_dependencies: Dict[str, List[int]] = {}
        steps: List[Step] = []

        for plan_step in sorted(plan_steps, key=lambda s: s.order):
            step_id = str(uuid.uuid4())
            order_to_step_id[plan_step.order] = step_id

            dependencies = self._extract_dependency_orders(plan_step.parameters)
            pending_dependencies[step_id] = dependencies

            tools = [plan_step.tool] if plan_step.tool else []
            required_artifacts = self._extract_required_artifacts(plan_step.parameters)

            parameters = {
                key: value for key, value in plan_step.parameters.items()
                if key in _STEP_CONTEXT_PARAMETERS
            }
            if plan_step.tool in _IQ_CAPABILITIES:
                if ticker and "ticker" not in parameters and plan_step.tool in {"iq_foundry_filings", "iq_web_news"}:
                    parameters["ticker"] = ticker
                self._validate_iq_parameters(plan_step.tool, parameters)
                if plan_step.tool in {"iq_work_read", "iq_work_retrieve", "iq_m365_retrieve"} and parameters["work_path"] not in input_task.description:
                    raise PlanParsingError("Work resource path must be explicitly supplied in the objective")
                if (
                    plan_step.tool == "iq_work_retrieve"
                    and parameters["work_path"] != (self.settings.iq_work_retrieval_scope_url or "").strip()
                ):
                    raise PlanParsingError("Work IQ retrieval must use the configured approved scope")
                if (
                    plan_step.tool == "iq_m365_retrieve"
                    and parameters["work_path"] != (self.settings.iq_m365_retrieval_scope_url or "").strip()
                ):
                    raise PlanParsingError("Microsoft 365 retrieval must use the configured approved scope")

            step = Step(
                id=step_id,
                data_type=DataType.STEP,
                session_id=session_id,
                plan_id=plan_id,
                user_id=user_id,
                action=plan_step.action,
                agent=self._map_agent_name_to_type(plan_step.agent),
                status=StepStatus.PLANNED,
                order=plan_step.order,
                timestamp=datetime.utcnow(),
                dependencies=[],
                required_artifacts=required_artifacts,
                tools=tools,
                parameters=parameters,
            )
            steps.append(step)

        # Resolve dependency order numbers to actual step IDs
        for step in steps:
            dep_orders = pending_dependencies.get(step.id, [])
            resolved: List[str] = []
            for dep_order in dep_orders:
                dep_id = order_to_step_id.get(dep_order)
                if dep_id:
                    resolved.append(dep_id)
                else:
                    logger.warning(
                        "Unable to resolve dependency order",
                        step_id=step.id,
                        missing_order=dep_order,
                    )
            step.dependencies = resolved

        plan = Plan(
            id=plan_id,
            data_type=DataType.PLAN,
            session_id=session_id,
            user_id=user_id,
            initial_goal=input_task.description,
            overall_status=PlanStatus.IN_PROGRESS,
            total_steps=len(steps),
            completed_steps=0,
            failed_steps=0,
            ticker=ticker,
            scope=input_task.scope,
            timestamp=datetime.utcnow(),
        )

        return plan, steps

    @staticmethod
    def _validate_iq_parameters(tool: str, parameters: Dict[str, Any]) -> None:
        required = {
            "iq_foundry_filings": ("ticker", "iq_topic"),
            "iq_web_news": ("ticker",),
            "iq_work_read": ("work_path", "iq_question"),
            "iq_work_retrieve": ("work_path", "iq_question"),
            "iq_m365_retrieve": ("work_path", "iq_question"),
            "iq_fabric_query": ("iq_question",),
        }[tool]
        if any(not isinstance(parameters.get(key), str) or not parameters[key].strip() for key in required):
            raise PlanParsingError("IQ step is missing an explicitly reviewed parameter")
        if tool == "iq_foundry_filings" and parameters["iq_topic"] not in {"risk_factors", "business_overview"}:
            raise PlanParsingError("IQ filings step has an unsupported reviewed topic")
        if tool in {"iq_work_read", "iq_work_retrieve", "iq_m365_retrieve", "iq_fabric_query"} and parameters["iq_question"] not in {
            "summarize", "key_risks", "financial_metrics"
        }:
            raise PlanParsingError("IQ step requires a reviewed question token, not free text")

    def _validate_plan_steps(self, plan_steps: List[PlanStep]) -> None:
        """Reject unknown tools and dependency edges rather than silently dropping them."""
        orders = [step.order for step in plan_steps]
        if not orders or any(order <= 0 for order in orders) or len(set(orders)) != len(orders):
            raise PlanParsingError("Plan step numbers must be positive and unique")
        known_orders = set(orders)
        for step in plan_steps:
            agent = self.available_agents.get(step.agent)
            if not agent:
                raise PlanParsingError("Plan references an unknown agent")
            if step.tool not in agent.get("tools", []):
                raise PlanParsingError("Plan references an unsupported tool")
            try:
                validate_tool_parameters(step.tool, step.parameters)
            except (TypeError, ValueError) as exc:
                raise PlanParsingError(str(exc)) from None
            if step.tool == "iq_work_retrieve" and not self._work_retrieval_enabled():
                raise PlanParsingError("Work IQ preview retrieval is not approved or enabled")
            if step.tool == "iq_m365_retrieve" and not self._m365_retrieval_enabled():
                raise PlanParsingError("Microsoft 365 retrieval is not approved or enabled")
            dependencies = self._extract_dependency_orders(step.parameters)
            if any(dependency not in known_orders or dependency >= step.order for dependency in dependencies):
                raise PlanParsingError("Plan contains an unresolved or non-prior dependency")

    @staticmethod
    def _extract_dependency_orders(parameters: Dict[str, Any]) -> List[int]:
        """Extract dependency orders from planner parameters."""
        raw = parameters.get("dependencies")
        if raw is None:
            raw = parameters.get("dependency")
        if raw is None or raw == "" or raw == []:
            return []

        if isinstance(raw, list):
            candidates = raw
        elif isinstance(raw, str):
            candidates = [part.strip() for part in raw.strip("[]").split(",") if part.strip()]
        else:
            candidates = [raw]

        orders: List[int] = []
        for item in candidates:
            try:
                if isinstance(item, bool) or (isinstance(item, float) and not item.is_integer()):
                    raise ValueError
                orders.append(int(item))
            except (TypeError, ValueError) as exc:
                raise PlanParsingError("Plan contains an invalid dependency") from exc
        return orders

    @staticmethod
    def _extract_required_artifacts(parameters: Dict[str, Any]) -> List[str]:
        """Extract required artifact hints from planner parameters."""
        artifacts = parameters.get("required_artifacts") or parameters.get("artifacts")
        if not artifacts:
            return []
        if isinstance(artifacts, list):
            return [str(item) for item in artifacts]
        if isinstance(artifacts, str):
            return [item.strip() for item in artifacts.split(",") if item.strip()]
        return [str(artifacts)]

    async def get_plan_with_steps(
        self,
        plan_id: str,
        session_id: str
    ) -> Optional[PlanWithSteps]:
        """
        Retrieve plan with all its steps from CosmosDB.
        
        Args:
            plan_id: Plan identifier
            session_id: Session identifier (partition key)
            
        Returns:
            PlanWithSteps with full plan and step details, or None if not found
        """
        logger.info("Retrieving plan with steps", plan_id=plan_id)

        try:
            # Get plan from Cosmos
            plan = await self.cosmos.get_plan(plan_id, session_id)
            if not plan:
                logger.warning("Plan not found", plan_id=plan_id)
                return None

            # Get all steps for this plan
            steps = await self.cosmos.get_steps_by_plan(plan_id, session_id)
            if len(steps) != plan.total_steps:
                raise PlanIntegrityError("Persisted plan has an incomplete step set")

            approval = await self._plan_approval_record(plan, steps) if self.settings.require_plan_approval else None
            # Create PlanWithSteps response
            plan_with_steps = PlanWithSteps(
                id=plan.id,
                initial_goal=plan.initial_goal,
                session_id=plan.session_id,
                user_id=plan.user_id,
                summary=plan.summary,
                overall_status=plan.overall_status,
                revision=plan.revision,
                human_clarification_request=plan.human_clarification_request,
                human_clarification_response=plan.human_clarification_response,
                total_steps=plan.total_steps,
                completed_steps=plan.completed_steps,
                failed_steps=plan.failed_steps,
                timestamp=plan.timestamp,
                ticker=plan.ticker,
                scope=plan.scope,
                steps=steps,
                plan_approved=not self.settings.require_plan_approval or bool(
                    approval and approval.decision == "approved"
                ),
                plan_approver=(approval.approver_upn or approval.approver_oid) if approval else None,
                steps_requiring_approval=sum(
                    1 for step in steps
                    if step.human_approval_status == HumanFeedbackStatus.REQUESTED
                    and step.status in {StepStatus.PLANNED, StepStatus.AWAITING_FEEDBACK, StepStatus.ACTION_REQUESTED}
                ),
            )

            logger.info(
                "Plan retrieved",
                plan_id=plan_id,
                steps_count=len(steps)
            )

            return plan_with_steps

        except Exception as e:
            logger.error(
                "Failed to retrieve plan",
                error_type=type(e).__name__,
                plan_id=plan_id
            )
            raise

    async def handle_step_approval(
        self,
        feedback: HumanFeedback,
        *,
        actor: Optional[ApprovalActor] = None,
        assertion: Optional[str] = None,
    ) -> ActionResponse:
        """Serialize plan mutations across processes and audit the decision before execution."""
        if not feedback.step_id:
            raise ValueError("step_id is required")
        key = (feedback.session_id, feedback.step_id)
        lock = self._approval_locks.setdefault(key, asyncio.Lock())
        async with lock:
            async with self.lock_plan(feedback.plan_id) as lease:
                return await self._handle_step_approval_locked(
                    feedback, actor=actor, assertion=assertion, lease=lease
                )

    async def _handle_step_approval_locked(
        self,
        feedback: HumanFeedback,
        *,
        actor: Optional[ApprovalActor],
        assertion: Optional[str],
        lease: WorkflowLease,
    ) -> ActionResponse:
        """
        Handle human approval/rejection of a step and execute if approved.
        
        Args:
            feedback: Human feedback with approval/rejection decision
            
        Returns:
            ActionResponse with execution results or rejection reason
        """
        logger.info(
            "Processing step approval",
            step_id=feedback.step_id,
            approved=feedback.approved,
            session_id=feedback.session_id
        )

        try:
            # Get step from Cosmos
            step = await self.cosmos.get_step(feedback.step_id, feedback.session_id)
            if not step:
                raise ValueError(f"Step {feedback.step_id} not found")
            if step.plan_id != feedback.plan_id or step.session_id != feedback.session_id:
                raise ValueError("Step does not belong to the requested plan and session")
            plan = await self.cosmos.get_plan(feedback.plan_id, feedback.session_id)
            steps = await self.cosmos.get_steps_by_plan(feedback.plan_id, feedback.session_id)
            if not plan or len(steps) != plan.total_steps:
                raise PlanIntegrityError("Persisted plan has an incomplete step set")
            self._check_actor(actor, plan.user_id)
            if plan.overall_status != PlanStatus.IN_PROGRESS:
                raise StepAlreadyDecidedError("Plan is not in progress")
            if any(candidate.status == StepStatus.EXECUTING for candidate in steps):
                raise StepAlreadyDecidedError("A step is executing or requires recovery review")
            if step.user_id != plan.user_id:
                raise ApprovalMismatchError("Step owner does not match the plan")
            if self.settings.require_plan_approval:
                plan_approval = await self._plan_approval_record(plan, steps)
                if plan_approval is None or plan_approval.decision != "approved":
                    raise ApprovalMismatchError("Review and approve the current plan first")
            if step.status not in {
                StepStatus.PLANNED, StepStatus.AWAITING_FEEDBACK, StepStatus.ACTION_REQUESTED, StepStatus.APPROVED
            }:
                raise StepAlreadyDecidedError("Step has already been decided or is executing")
            approval_hash = feedback.approval_hash or ""
            if len(approval_hash) != 64 or not all(char in "0123456789abcdef" for char in approval_hash) or not hmac.compare_digest(
                approval_hash, step.approval_hash
            ):
                logger.warning("hitl.approval.session_mismatch")
                raise ApprovalMismatchError("Step changed or approval is missing; refresh and review it again")
            if feedback.updated_action is not None and feedback.updated_action != step.action:
                raise ApprovalMismatchError("Save and review the changed action before approving")
            if feedback.approved and feedback.human_feedback not in (None, step.human_feedback):
                raise ApprovalMismatchError("Save and review feedback before approving")
            if "iq_work_retrieve" in step.tools and (
                len(step.tools) != 1
                or not self._work_retrieval_enabled()
                or step.parameters.get("work_path") != (self.settings.iq_work_retrieval_scope_url or "").strip()
            ):
                raise ApprovalMismatchError("Work IQ preview retrieval is not approved for this reviewed scope")
            if "iq_m365_retrieve" in step.tools and (
                len(step.tools) != 1
                or not self._m365_retrieval_enabled()
                or step.parameters.get("work_path") != (self.settings.iq_m365_retrieval_scope_url or "").strip()
            ):
                raise ApprovalMismatchError("Microsoft 365 retrieval is not approved for this reviewed scope")

            if feedback.approved:
                for tool in step.tools:
                    try:
                        validate_tool_parameters(tool, step.parameters)
                    except (TypeError, ValueError) as exc:
                        raise ApprovalMismatchError(str(exc)) from None
                deps_met, dep_reason = await self._check_dependencies(step)
                if not deps_met:
                    return ActionResponse(
                        step_id=step.id,
                        plan_id=step.plan_id,
                        session_id=step.session_id,
                        success=False,
                        result=f"Cannot execute step: {dep_reason}",
                        metadata={"dependencies_unmet": True, "reason": dep_reason},
                    )

            logger.info(
                "Step retrieved from Cosmos",
                step_id=step.id,
                agent=step.agent.value,
                dependencies=step.dependencies,
                num_dependencies=len(step.dependencies) if step.dependencies else 0,
                tools=step.tools
            )

            result: ActionResponse | None = None

            async def apply_decision() -> None:
                nonlocal result
                await lease.advance("audit_recorded")
                if feedback.approved:
                    await lease.advance("executing")
                    reviewed_feedback = feedback.model_copy(update={"human_feedback": step.human_feedback})
                    result = await self._execute_step(
                        step, reviewed_feedback, actor=actor, assertion=assertion
                    )
                    if result.success:
                        logger.info("Step executed successfully", step_id=step.id, agent=step.agent.value)
                    else:
                        logger.warning("Step execution did not succeed", step_id=step.id)
                else:
                    step.status = StepStatus.REJECTED
                    step.human_approval_status = HumanFeedbackStatus.REJECTED
                    step.agent_reply = feedback.human_feedback or "Rejected by user"
                    await self.cosmos.update_step(step)
                    result = ActionResponse(
                        step_id=step.id,
                        plan_id=step.plan_id,
                        session_id=feedback.session_id,
                        success=True,
                        result="Step rejected by user",
                        metadata={"feedback": feedback.human_feedback},
                    )
                await self._update_plan_status_if_complete(step.plan_id, step.session_id)
                await lease.advance("persisted")

            await lease.begin(
                "step_approval",
                session_id=plan.session_id,
                target_id=step.id,
                payload_sha256=approval_hash,
            )
            await self._approval_service().decide(
                run_id=plan.id,
                session_id=plan.session_id,
                kind="step_approval",
                target=step.id,
                payload_sha256=approval_hash,
                approved=feedback.approved,
                actor=actor,
                after_audit=apply_decision,
            )
            if result is None:
                raise RuntimeError("Approval workflow did not apply the decision")
            lease.unsafe = False
            return result

        except Exception as e:
            logger.error(
                "Failed to handle step approval",
                error_type=type(e).__name__,
                step_id=feedback.step_id
            )
            raise

    async def _check_dependencies(self, step: Step) -> tuple[bool, str]:
        """
        Check if all dependencies for a step are met.
        
        Dependencies are considered met if they are either:
        - COMPLETED: Successfully executed
        - REJECTED: User chose to skip, but dependent step can still proceed if approved
        
        Args:
            step: Step to check dependencies for
            
        Returns:
            Tuple of (dependencies_met: bool, reason: str)
        """
        if not step.dependencies:
            return True, "No dependencies"
        
        unmet_dependencies = []
        rejected_dependencies = []
        
        for dep_id in step.dependencies:
            try:
                dep_step = await self.cosmos.get_step(dep_id, step.session_id)
                
                # Allow execution if dependency is completed OR rejected (user decision)
                if dep_step.status == StepStatus.COMPLETED:
                    continue  # Dependency met successfully
                elif dep_step.status == StepStatus.REJECTED:
                    rejected_dependencies.append(dep_id)
                    continue  # Dependency rejected, but allow user to proceed if they approve
                else:
                    # Dependency is still pending/planned/running
                    unmet_dependencies.append(f"{dep_id} (Status: {dep_step.status})")
                    
            except Exception as e:
                logger.warning("Could not find dependency step", step_id=dep_id, error_type=type(e).__name__)
                unmet_dependencies.append(f"Unknown step {dep_id}")
        
        if unmet_dependencies:
            reason = f"Waiting for dependencies: {', '.join(unmet_dependencies)}"
            return False, reason
        
        # Log if proceeding with rejected dependencies
        if rejected_dependencies:
            logger.warning(
                "Step proceeding with rejected dependencies",
                step_id=step.id,
                rejected_deps=rejected_dependencies
            )
            return True, f"Proceeding despite {len(rejected_dependencies)} rejected dependency(ies)"
        
        return True, "All dependencies met"

    async def _get_dependency_artifacts(self, step: Step) -> Dict[str, Any]:
        """
        Collect artifacts from all dependency steps.
        
        Args:
            step: Step to collect dependency artifacts for
            
        Returns:
            Dictionary containing all artifacts from dependent steps
        """
        all_artifacts = []
        
        logger.info(
            f"Collecting dependency artifacts for step {step.id}",
            num_dependencies=len(step.dependencies),
            dependency_ids=step.dependencies
        )
        
        for dep_id in step.dependencies:
            try:
                dep_step = await self.cosmos.get_step(dep_id, step.session_id)
                if dep_step.status == StepStatus.REJECTED:
                    continue
                before = len(all_artifacts)
                logger.info(
                    f"Processing dependency step {dep_id}",
                    action_length=len(dep_step.action),
                    dep_agent=dep_step.agent.value,
                    dep_status=dep_step.status,
                    has_reply=bool(dep_step.agent_reply),
                    dep_tools=dep_step.tools
                )
                
                # Get messages from the dependency step that contain artifacts
                messages = await self.cosmos.get_messages(
                    session_id=dep_step.session_id,
                    plan_id=dep_step.plan_id,
                    step_id=dep_id
                )
                
                logger.info(f"Found {len(messages)} messages for dependency step {dep_id}")
                
                # Extract artifacts from messages
                for msg in messages:
                    if msg.metadata and "artifact" in msg.metadata:
                        artifact_payload = dict(msg.metadata["artifact"])
                        self._enrich_artifact(artifact_payload, dep_step)
                        all_artifacts.append(artifact_payload)
                        logger.info("Found artifact in message metadata", keys=list(artifact_payload.keys()))
                
                # Also include the step's result as an artifact
                if dep_step.agent_reply:
                    artifact = {
                        "type": "step_result",
                        "step_id": dep_id,
                        "step_order": dep_step.order,
                        "step_number": dep_step.order,
                        "agent": dep_step.agent.value,
                        "action": dep_step.action,
                        "content": dep_step.agent_reply,
                        "output": dep_step.agent_reply,
                        "tools": dep_step.tools or [],
                    }
                    all_artifacts.append(artifact)
                    logger.info(
                        f"Added step result as artifact",
                        agent=dep_step.agent.value,
                        tools=dep_step.tools,
                        content_length=len(dep_step.agent_reply)
                    )
                if len(all_artifacts) == before:
                    raise DataUnavailableError("research")
                    
            except DataUnavailableError:
                raise
            except Exception as e:
                logger.error("Could not retrieve dependency artifacts", step_id=dep_id, error_type=type(e).__name__)
                raise DataUnavailableError("research") from None
        
        logger.info(
            f"Total artifacts collected",
            num_artifacts=len(all_artifacts),
            step_id=step.id
        )
        
        return {"dependency_artifacts": all_artifacts}

    def _enrich_artifact(self, artifact: Dict[str, Any], source_step: Step) -> None:
        """Backfill common metadata on an artifact gathered from Cosmos."""
        artifact.setdefault("type", "step_result")
        artifact.setdefault("step_id", source_step.id)

        step_order = getattr(source_step, "order", None)
        if step_order is not None:
            artifact.setdefault("step_order", step_order)
            artifact.setdefault("step_number", step_order)

        agent_name = source_step.agent.value if hasattr(source_step.agent, "value") else str(source_step.agent)
        artifact.setdefault("agent", agent_name)
        artifact.setdefault("action", source_step.action)

        if "output" not in artifact and "content" in artifact:
            artifact["output"] = artifact["content"]
        if "content" not in artifact and "output" in artifact:
            artifact["content"] = artifact["output"]

        tools = source_step.tools or []
        existing_tools = artifact.get("tools")
        if not existing_tools:
            artifact["tools"] = tools
        elif isinstance(existing_tools, list):
            artifact["tools"] = list({*existing_tools, *tools})

    def _is_synthesis_agent(self, step: Step) -> bool:
        """
        Determine if this step is using a synthesis agent that needs comprehensive context.
        Synthesis agents (Forecaster, Report, Summarizer) analyze and combine outputs from multiple previous steps.
        
        Args:
            step: Step to check
            
        Returns:
            True if this is a synthesis agent
        """
        synthesis_agents = [AgentType.FORECASTER, AgentType.REPORT, AgentType.SUMMARIZER]
        is_synthesis = step.agent in synthesis_agents
        
        logger.info(
            f"Checking if synthesis agent",
            step_id=step.id,
            agent=step.agent.value,
            is_synthesis=is_synthesis
        )
        
        return is_synthesis

    async def _get_session_context(self, step: Step) -> Dict[str, Any]:
        """
        Collect outputs from ALL previous completed steps in the session.
        This is used for synthesis agents (Forecaster, Report) that need comprehensive context.
        
        Args:
            step: Current step being executed
            
        Returns:
            Dictionary containing all previous step results
        """
        logger.info(
            f"Collecting session context for synthesis agent",
            step_id=step.id,
            agent=step.agent.value,
            plan_id=step.plan_id
        )
        
        # Get all steps in the plan
        all_steps = await self.cosmos.get_steps_by_plan(step.plan_id, step.session_id)
        
        # Filter to completed steps that come before this step
        previous_steps = [
            s for s in all_steps 
            if s.status == StepStatus.COMPLETED and s.order < step.order
        ]
        
        logger.info(
            f"Found {len(previous_steps)} previous completed steps",
            step_id=step.id,
            current_order=step.order,
            all_steps_count=len(all_steps)
        )
        
        # Collect all outputs
        session_artifacts = []
        for prev_step in sorted(previous_steps, key=lambda s: s.order):
            if prev_step.agent_reply:
                artifact = {
                    "type": "step_result",
                    "step_id": prev_step.id,
                    "step_order": prev_step.order,
                    "step_number": prev_step.order,
                    "agent": prev_step.agent.value,
                    "action": prev_step.action,
                    "content": prev_step.agent_reply,
                    "output": prev_step.agent_reply,
                    "tools": prev_step.tools or []
                }
                session_artifacts.append(artifact)
                logger.info(
                    f"Added session context from step {prev_step.order}",
                    agent=prev_step.agent.value,
                    tools=prev_step.tools,
                    content_length=len(prev_step.agent_reply),
                )
        
        logger.info(
            f"Total session artifacts collected for synthesis",
            num_artifacts=len(session_artifacts),
            step_id=step.id
        )
        
        return {"session_context": session_artifacts}

    async def _execute_step(
        self,
        step: Step,
        feedback: HumanFeedback,
        *,
        actor: Optional[ApprovalActor] = None,
        assertion: Optional[str] = None,
    ) -> ActionResponse:
        """
        Execute a single plan step using native MAF agents.

        Execution strategy:
        - Prefer direct calls to the agent's ``process`` helper for single-agent work.
        - When collaboration is required, orchestrate a shared workflow via ``MAFOrchestrator``.
        - Fall back to a sequential workflow for agents that do not expose ``process``.

        Args:
            step: Step to execute
            feedback: User feedback with optional additional context

        Returns:
            ActionResponse with execution results
        """
        logger.info(
            "Executing step",
            step_id=step.id,
            agent=step.agent.value,
            action_length=len(step.action),
            dependencies=step.dependencies,
            num_dependencies=len(step.dependencies) if step.dependencies else 0,
            tools=step.tools
        )

        try:
            # Check if dependencies are met
            deps_met, dep_reason = await self._check_dependencies(step)
            if not deps_met:
                logger.warning(
                    "Step dependencies not met",
                    step_id=step.id,
                    reason=dep_reason
                )
                return ActionResponse(
                    step_id=step.id,
                    plan_id=step.plan_id,
                    session_id=feedback.session_id,
                    success=False,
                    result=f"Cannot execute step: {dep_reason}",
                    metadata={"dependencies_unmet": True, "reason": dep_reason}
                )
            
            agent_name = step.agent.value
            agent_instance = self.registered_agents.get(agent_name)
            if agent_instance is None:
                try:
                    agent_instance = self.orchestrator.get_agent(agent_name)
                except KeyError:
                    agent_instance = None

            logger.info(
                "Resolved agent for execution",
                agent_name=agent_name,
                agent_class=type(agent_instance).__name__ if agent_instance else "None",
                has_process_method=bool(agent_instance and hasattr(agent_instance, "process")),
            )
            
            # Build task description and context with ticker
            task, context = await self._build_task_and_context_from_step(step, feedback)
            if step.tools:
                context["planned_tools"] = list(step.tools)
            if assertion and (_contains_assertion(task, assertion) or _contains_assertion(context, assertion)):
                raise ValueError("A delegated assertion cannot enter checkpointed workflow input")
            
            # Add comprehensive context based on agent type
            if self._is_synthesis_agent(step):
                # Synthesis agents (Forecaster, Report) need ALL previous step outputs
                session_ctx = await self._get_session_context(step)
                context.update(session_ctx)
                if not any(
                    context.get(key)
                    for key in ("session_context", "dependency_artifacts", "previous_results", "artifacts")
                ):
                    raise DataUnavailableError("research")
                logger.info(
                    "Added comprehensive session context for synthesis agent",
                    step_id=step.id,
                    agent=step.agent.value,
                    num_session_artifacts=len(session_ctx.get("session_context", []))
                )
            elif step.dependencies:
                # Regular agents only need explicit dependency artifacts
                dep_artifacts = await self._get_dependency_artifacts(step)
                context.update(dep_artifacts)
                logger.info(
                    "Added dependency artifacts to context",
                    step_id=step.id,
                    num_artifacts=len(dep_artifacts.get("dependency_artifacts", []))
                )
            
            logger.info(
                "Task and context built for step execution",
                step_id=step.id,
                ticker=context.get('ticker'),
                context_keys=list(context.keys())
            )
            self._validate_required_artifacts(step, context)

            # Get tools for the agent(s) involved
            tools = self._get_tools_for_step(step)
            if tools and "requested_tools" not in context:
                context["requested_tools"] = tools

            # A reviewed plan step names one agent; do not infer additional unapproved agents.
            requires_collaboration = False
            
            # Update step status to EXECUTING and add progress message
            step.status = StepStatus.EXECUTING
            step.human_approval_status = HumanFeedbackStatus.ACCEPTED
            step.human_feedback = feedback.human_feedback
            await self.cosmos.update_step(step)
            logger.info(
                "Step status updated to EXECUTING",
                step_id=step.id,
                status=step.status
            )
            
            # Store progress message
            progress_message = AgentMessage(
                id=str(uuid.uuid4()),
                data_type=DataType.MESSAGE,
                session_id=feedback.session_id,
                user_id=step.user_id,
                plan_id=step.plan_id,
                step_id=step.id,
                content=f"🔄 {agent_name} is analyzing {context.get('ticker', 'data')}...",
                source=step.agent.value,
                message_type="progress",
                created_at=datetime.utcnow(),
                metadata={"progress": True}
            )
            await self.cosmos.add_message(progress_message)
            logger.info(
                "Progress message stored",
                step_id=step.id,
                message_id=progress_message.id,
                content_length=len(progress_message.content),
            )
            
            span_attributes = {
                "maf.plan_id": step.plan_id,
                "maf.session_id": step.session_id,
                "maf.step_id": step.id,
                "maf.step_order": getattr(step, "order", None),
                "maf.agent": agent_name,
                "maf.requires_collaboration": requires_collaboration,
            }
            ticker = context.get("ticker")
            if ticker:
                span_attributes["maf.ticker"] = ticker
            if tools:
                span_attributes["maf.requested_tools"] = ",".join(tools)

            with self._tracer.start_as_current_span(
                f"invoke_agent.{agent_name}",
                kind=SpanKind.CLIENT,
            ) as span:
                for key, value in span_attributes.items():
                    if value is not None:
                        span.set_attribute(key, value)

                if any(tool in _IQ_CAPABILITIES for tool in step.tools):
                    if len(step.tools) != 1 or actor is None:
                        raise ValueError("An IQ step must name exactly one reviewed tool")
                    from .iq_step_resolver import resolve_iq_step

                    iq_result = await resolve_iq_step(step, actor, assertion)
                    if (
                        iq_result is None
                        or not isinstance(iq_result.text, str)
                        or not iq_result.text.strip()
                        or not isinstance(iq_result.metadata, dict)
                    ):
                        raise DataUnavailableError("research")
                    metadata_json = json.dumps(iq_result.metadata, ensure_ascii=False)
                    if assertion and (assertion in iq_result.text or assertion in metadata_json):
                        raise RuntimeError("IQ result contained a delegated assertion")
                    result = SimpleNamespace(result=iq_result.text, metadata=iq_result.metadata)
                    span.set_attribute("maf.execution_mode", "reviewed_iq_tool")
                elif not requires_collaboration and agent_instance and hasattr(agent_instance, "process"):
                    if assertion and (_contains_assertion(task, assertion) or _contains_assertion(context, assertion)):
                        raise ValueError("A delegated assertion cannot enter checkpointed workflow input")
                    logger.info(
                        "Executing approved specialist in checkpointed sequential workflow",
                        agent_name=agent_name,
                        ticker=ticker,
                        task_length=len(task),
                    )
                    execution_storage = self._approval_service().checkpoint_storage(
                        step.plan_id,
                        f"step-execution:{step.id}:{feedback.approval_hash}",
                        feedback.session_id,
                    )
                    result_text = await run_approved_step(
                        agent_instance,
                        task,
                        context,
                        session_id=feedback.session_id,
                        storage=execution_storage,
                    )
                    if assertion and assertion in result_text:
                        raise ValueError("A delegated assertion cannot enter a workflow result")
                    span.set_attribute("maf.execution_mode", "sequential_workflow")
                    result = SimpleNamespace(
                        result=result_text or "",
                        metadata={
                            "mode": "sequential_workflow",
                            "agent": agent_name,
                            "tools": tools,
                        },
                    )
                else:
                    if requires_collaboration:
                        workflow_agents = self._select_collaborating_agents(step)
                        logger.info(
                            "Executing collaborative workflow",
                            agents=workflow_agents,
                            step_id=step.id,
                        )
                        span.set_attribute("maf.execution_mode", "collaborative_workflow")
                        span.set_attribute("maf.collaborators", ",".join(workflow_agents))
                        result = await self._execute_via_workflow(
                            workflow_agents,
                            task,
                            context,
                            concurrent=True,
                        )
                    else:
                        logger.info(
                            "Executing via sequential workflow fallback",
                            agent_name=agent_name,
                            step_id=step.id,
                        )
                        span.set_attribute("maf.execution_mode", "sequential_workflow")
                        result = await self._execute_via_workflow(
                            [agent_name],
                            task,
                            context,
                            concurrent=False,
                        )

            if tools and hasattr(result, "metadata") and isinstance(result.metadata, dict):
                result.metadata.setdefault("tools", tools)

            # Store agent message in Cosmos
            message = AgentMessage(
                id=str(uuid.uuid4()),
                data_type=DataType.MESSAGE,
                session_id=feedback.session_id,
                user_id=step.user_id,  # Add user_id
                plan_id=step.plan_id,
                step_id=step.id,
                content=str(result.result),
                source=step.agent.value,  # Use 'source' not 'agent_name'
                message_type="action_response",
                created_at=datetime.utcnow(),
                metadata={
                    "execution_context": result.metadata if hasattr(result, "metadata") else {}
                }
            )

            await self.cosmos.add_message(message)

            # The step is the authoritative commit marker for this exact message.
            step.agent_reply = str(result.result)
            step.result_message_id = message.id
            step.status = StepStatus.COMPLETED
            await self.cosmos.update_step(step)

            logger.info(
                "Step execution completed",
                step_id=step.id,
                agent=step.agent.value  # Use agent.value
            )

            return ActionResponse(
                step_id=step.id,
                plan_id=step.plan_id,
                session_id=feedback.session_id,
                success=True,
                result=str(result.result) if hasattr(result, 'result') else "Execution completed",
                metadata={"message_id": message.id}
            )

        except Exception as e:
            logger.error("Step execution failed", error_type=type(e).__name__, step_id=step.id, agent=step.agent.value)
            safe_error = (
                str(e) if isinstance(e, DataUnavailableError)
                else "Step execution failed. Check provider access and backend logs."
            )

            # Store error message
            error_message = AgentMessage(
                id=str(uuid.uuid4()),
                data_type=DataType.MESSAGE,
                session_id=feedback.session_id,
                user_id=step.user_id,  # Add user_id
                plan_id=step.plan_id,
                step_id=step.id,
                content=safe_error,
                source=step.agent.value,  # Use 'source' not 'agent_name'
                message_type="error",
                created_at=datetime.utcnow(),
                metadata={"error": True}
            )

            await self.cosmos.add_message(error_message)
            
            # Update step status to FAILED
            step.status = StepStatus.FAILED
            step.agent_reply = None
            step.result_message_id = None
            await self.cosmos.update_step(step)

            return ActionResponse(
                step_id=step.id,
                plan_id=step.plan_id,
                session_id=feedback.session_id,
                success=False,
                result=None,
                error=safe_error
            )

    @staticmethod
    def _validate_required_artifacts(step: Step, context: Dict[str, Any]) -> None:
        if not step.required_artifacts:
            return
        available: set[str] = set()
        for key in ("dependency_artifacts", "session_context", "artifacts"):
            for artifact in context.get(key) or []:
                if not isinstance(artifact, dict) or not (artifact.get("content") or artifact.get("output")):
                    continue
                available.update(str(value) for value in (artifact.get("type"), artifact.get("agent")) if value)
                available.update(str(tool) for tool in (artifact.get("tools") or []))
        if any(required not in available for required in step.required_artifacts):
            raise DataUnavailableError("research")

    async def _execute_via_workflow(
        self,
        agent_names: Sequence[str],
        task: str,
        context: Dict[str, Any],
        *,
        concurrent: bool,
    ) -> SimpleNamespace:
        """Run a MAF workflow for the supplied agents and return a result namespace."""

        if not agent_names:
            raise ValueError("At least one agent is required to execute a workflow")

        prompt = self._build_workflow_prompt(task, context)
        logger.info(
            "Starting workflow execution",
            agents=list(agent_names),
            concurrent=concurrent and len(agent_names) > 1,
            prompt_length=len(prompt),
        )

        if concurrent and len(agent_names) > 1:
            workflow_result = await self.orchestrator.run_concurrent(agent_names, prompt, context=context)
        else:
            workflow_result = await self.orchestrator.run_sequential(agent_names, prompt, context=context)

        text = "\n\n".join(message.text for message in workflow_result.messages if message.text and message.text.strip())
        if not text:
            raise RuntimeError("Workflow returned no output")
        logger.info(
            "Workflow execution finished",
            agents=list(agent_names),
            result_length=len(text) if text else 0,
        )

        return SimpleNamespace(
            result=text or "",
            metadata={
                "mode": "workflow",
                "agents": list(agent_names),
                "concurrent": concurrent and len(agent_names) > 1,
            },
        )

    def _build_workflow_prompt(self, task: str, context: Dict[str, Any]) -> str:
        """Render a rich prompt that includes task details and contextual artifacts."""

        lines = [
            "Collaborative Research Task:",
            task.strip(),
            "",
        ]

        ticker = context.get("ticker")
        scope = context.get("scope") or context.get("objective_scope")

        if ticker:
            lines.append(f"Ticker: {ticker}")
        if scope:
            lines.append(f"Scope: {scope}")

        additional_keys = {
            key: value
            for key, value in context.items()
            if key not in {"ticker", "scope", "objective_scope", "dependency_artifacts", "session_context"}
            and not isinstance(value, (list, dict))
        }

        if additional_keys:
            lines.append("Context Attributes:")
            for key, value in additional_keys.items():
                lines.append(f"- {key}: {value}")

        artifacts: List[Dict[str, Any]] = []
        artifacts.extend(context.get("dependency_artifacts") or [])
        artifacts.extend(context.get("session_context") or [])

        if artifacts:
            lines.append("")
            lines.append("Relevant Prior Findings:")
            for artifact in artifacts:
                artifact_type = artifact.get("type") or artifact.get("agent") or "artifact"
                content = artifact.get("content") or artifact.get("summary") or ""
                truncated = content[:400] + ("..." if content and len(content) > 400 else "")
                lines.append(f"- {artifact_type}: {truncated}")

        lines.append("")
        lines.append("Please collaborate to produce a concise, data-backed response.")

        return "\n".join(lines)

    async def _update_plan_status_if_complete(self, plan_id: str, session_id: str) -> None:
        """
        Check if all steps in a plan are complete and update plan status accordingly.
        
        Args:
            plan_id: The plan ID to check
            session_id: The session ID
        """
        try:
            logger.info("Checking plan status for completion", plan_id=plan_id, session_id=session_id)
            
            # Get the plan
            plan = await self.cosmos.get_plan(plan_id, session_id)
            if not plan:
                logger.warning("Plan not found for status update", plan_id=plan_id)
                return
            
            # Get all steps for this plan
            steps = await self.cosmos.get_steps_by_plan(plan_id, session_id)
            if not steps:
                logger.warning("No steps found for plan", plan_id=plan_id)
                return
            if len(steps) != plan.total_steps:
                raise PlanIntegrityError("Persisted plan has an incomplete step set")
            
            # Count step statuses
            total_steps = len(steps)
            completed_steps = sum(1 for s in steps if s.status == StepStatus.COMPLETED)
            failed_steps = sum(1 for s in steps if s.status == StepStatus.FAILED)
            rejected_steps = sum(1 for s in steps if s.status == StepStatus.REJECTED)
            
            logger.info("Step status breakdown", 
                       plan_id=plan_id,
                       total=total_steps,
                       completed=completed_steps,
                       failed=failed_steps,
                       rejected=rejected_steps)
            
            # Calculate finished steps (terminal states: completed, failed, or rejected)
            finished_steps = completed_steps + failed_steps + rejected_steps
            
            # Update plan metadata
            plan.total_steps = total_steps
            plan.completed_steps = completed_steps
            plan.failed_steps = failed_steps
            
            # Determine overall plan status
            if finished_steps == total_steps:
                # All steps have reached a terminal state
                if failed_steps > 0:
                    plan.overall_status = PlanStatus.FAILED
                    logger.info("Plan failed - one or more steps failed", plan_id=plan_id, failed=failed_steps)
                elif rejected_steps == total_steps:
                    plan.overall_status = PlanStatus.CANCELLED
                    logger.info("Plan cancelled - all steps were rejected", plan_id=plan_id)
                else:
                    plan.overall_status = PlanStatus.COMPLETED
                    logger.info("Plan completed", 
                              plan_id=plan_id, 
                              completed=completed_steps,
                              rejected=rejected_steps,
                              failed=failed_steps,
                              total=total_steps)
            # else: keep IN_PROGRESS if there are still pending steps
            
            # Update the plan in Cosmos
            await self.cosmos.update_plan(plan)
            
            logger.info("Plan status updated", 
                       plan_id=plan_id, 
                       status=plan.overall_status,
                       completed=completed_steps,
                       total=total_steps)
            
        except Exception as e:
            logger.error("Failed to update plan status", plan_id=plan_id, error_type=type(e).__name__)
            raise

    async def _build_task_and_context_from_step(
        self,
        step: Step,
        feedback: HumanFeedback
    ) -> tuple[str, Dict[str, Any]]:
        """
        Build task description and context for agent execution.
        
        Args:
            step: Step to execute
            feedback: User feedback with optional context
            
        Returns:
            Tuple of (task description string, context dictionary with ticker/scope/previous_results)
        """
        task_parts = []
        context = {}
        
        # Try to get plan context for ticker/scope information
        try:
            plan = await self.cosmos.get_plan(step.plan_id, step.session_id)
            if plan:
                # Add ticker to context if available
                if plan.ticker:
                    context['ticker'] = plan.ticker
                    task_parts.append(f"Stock Ticker: {plan.ticker}")
                
                # Add scope context if available
                if plan.scope:
                    context['scope'] = plan.scope
                    task_parts.append(f"Analysis Scope: {', '.join(plan.scope)}")
                
                # Add separator if we added context
                if task_parts:
                    task_parts.append("")  # Empty line for separation
        except Exception as e:
            logger.warning(f"Could not fetch plan context: {str(e)}")
        
        # For Report agent, gather all previous step results
        if step.agent == AgentType.REPORT:
            try:
                # Get all messages for this plan from previous steps
                all_messages = await self.cosmos.get_messages_by_plan(step.plan_id)
                
                # Filter to only action_response messages (agent outputs)
                previous_results = []
                for msg in all_messages:
                    if msg.message_type == "action_response" and msg.step_id != step.id:
                        previous_results.append({
                            "agent": msg.source,
                            "content": msg.content
                        })
                
                if previous_results:
                    context['previous_results'] = previous_results
                    logger.info(
                        "Added previous results to Report agent context",
                        result_count=len(previous_results),
                        agents=[r['agent'] for r in previous_results]
                    )
            except Exception as e:
                logger.warning(f"Could not fetch previous results for Report agent: {str(e)}")
        
        # Add the main action
        task_parts.append(step.action)
        context.update({key: value for key, value in step.parameters.items() if key in _STEP_CONTEXT_PARAMETERS})

        # Add user feedback/clarification if provided
        if feedback.human_feedback:
            task_parts.append(f"\nUser feedback: {feedback.human_feedback}")

        task_description = "\n".join(task_parts)
        
        logger.info(
            "Built task and context",
            step_id=step.id,
            ticker=context.get('ticker'),
            has_scope=bool(context.get('scope'))
        )
        
        return task_description, context

    def _get_tools_for_step(self, step: Step) -> List[str]:
        """
        Return the reviewed tools, or the agent's capabilities for a legacy step.
        
        Args:
            step: The step to get tools for
            
        Returns:
            List of tool names
        """
        if step.tools:
            return list(step.tools)

        # Legacy steps without a recorded tool retain the agent's available capabilities.
        agent_name = step.agent.value
        agent_info = self.available_agents.get(agent_name, {})
        tools = [tool for tool in agent_info.get("tools", []) if tool not in _IQ_CAPABILITIES]
        
        logger.info(
            f"Tools for step",
            step_id=step.id,
            agent=agent_name,
            tools=tools
        )
        
        return tools


    def _get_available_agents(self) -> Dict[str, Dict[str, Any]]:
        """Get available agents and their capabilities with detailed tool information."""
        # Import agents to get their tool info
        from ..agents.company_agent import CompanyAgent
        from ..agents.forecaster_agent import ForecasterAgent
        
        company_tools = CompanyAgent.get_tools_info()
        company_tools_list = [f"{name}: {info['description']}" for name, info in company_tools.items()]
        
        forecaster_tools = ForecasterAgent.get_tools_info()
        forecaster_tools_list = [f"{name}: {info['description']}" for name, info in forecaster_tools.items()]
        
        agents = {
            AgentType.COMPANY.value: {
                "type": AgentType.COMPANY,
                "description": "Company intelligence via Yahoo Finance MCP Server and FMP API",
                "tools": list(company_tools.keys()),
                "tools_detailed": company_tools_list
            },
            AgentType.SEC.value: {
                "type": AgentType.SEC,
                "description": "SEC filings and regulatory document analysis",
                "tools": ["sec_filings", "form_10k", "form_10q"],
                "tools_detailed": ["sec_filings: Retrieve and analyze SEC filings"]
            },
            AgentType.EARNINGS.value: {
                "type": AgentType.EARNINGS,
                "description": "Earnings reports and call transcript analysis",
                "tools": ["earnings_data", "transcripts", "earnings_calendar"],
                "tools_detailed": ["transcripts: Analyze earnings call transcripts"]
            },
            AgentType.FUNDAMENTALS.value: {
                "type": AgentType.FUNDAMENTALS,
                "description": "Fundamental financial analysis and metrics",
                "tools": ["financial_ratios", "income_statement", "balance_sheet"],
                "tools_detailed": ["financial_ratios: Calculate and analyze financial ratios"]
            },
            AgentType.TECHNICALS.value: {
                "type": AgentType.TECHNICALS,
                "description": "Technical analysis and chart patterns",
                "tools": ["price_data", "indicators", "chart_patterns"],
                "tools_detailed": ["indicators: Calculate technical indicators"]
            },
            AgentType.FORECASTER.value: {
                "type": AgentType.FORECASTER,
                "description": "Stock price forecasting and prediction using sentiment analysis and trend prediction",
                "tools": list(forecaster_tools.keys()),
                "tools_detailed": forecaster_tools_list
            },
            AgentType.SUMMARIZER.value: {
                "type": AgentType.SUMMARIZER,
                "description": "Summarizes information and generates focused summaries from provided context. Use for sentiment analysis, news summaries, and data synthesis without additional structure",
                "tools": ["summarize_information", "generate_sentiment_summary", "create_news_summary", "synthesize_findings"],
                "tools_detailed": [
                    "summarize_information: Create concise summaries from context",
                    "generate_sentiment_summary: Analyze and summarize sentiment from news/data",
                    "create_news_summary: Summarize news articles",
                    "synthesize_findings: Combine insights from multiple sources"
                ]
            },
            AgentType.REPORT.value: {
                "type": AgentType.REPORT,
                "description": "Report generation, synthesis, and summarization of analysis from other agents. Use this for comprehensive research briefs and structured reports",
                "tools": ["document_generation", "data_aggregation", "summary_creation", "pattern_analysis"],
                "tools_detailed": [
                    "document_generation: Create comprehensive reports",
                    "data_aggregation: Combine data from multiple sources",
                    "pattern_analysis: Identify positive developments, concerns, and key factors from gathered data"
                ]
            }
        }
        flags = load_feature_flags(load_iq_flags_environment())
        for tool, (agent, flag, description) in _IQ_CAPABILITIES.items():
            if (
                flags.values[flag]
                and (tool != "iq_work_retrieve" or self._work_retrieval_enabled(flags))
                and (tool != "iq_m365_retrieve" or self._m365_retrieval_enabled(flags))
            ):
                agents[agent.value]["tools"].append(tool)
                agents[agent.value]["tools_detailed"].append(f"{tool}: {description}")
        return agents

    def _work_retrieval_enabled(self, flags: Any = None) -> bool:
        flags = flags or load_feature_flags(load_iq_flags_environment())
        return bool(
            flags.values["IQ_WORK_ENABLED"]
            and flags.values["IQ_WORK_BOUNDARY_SIGNOFF"]
            and flags.values["ALLOW_EXTERNAL_DATA_BOUNDARY"]
            and flags.values["FEATURE_WORK_IQ_PREVIEW"]
            and (self.settings.iq_work_retrieval_scope_url or "").strip()
            and (self.settings.iq_work_retrieval_preview_acceptance_id or "").strip()
            and (self.settings.iq_work_retrieval_exception_id or "").strip()
        )

    def _m365_retrieval_enabled(self, flags: Any = None) -> bool:
        flags = flags or load_feature_flags(load_iq_flags_environment())
        return bool(
            flags.values["IQ_WORK_ENABLED"]
            and flags.values["IQ_WORK_BOUNDARY_SIGNOFF"]
            and flags.values["ALLOW_EXTERNAL_DATA_BOUNDARY"]
            and flags.values["IQ_M365_RETRIEVAL_ENABLED"]
            and (self.settings.iq_m365_retrieval_scope_url or "").strip()
            and (self.settings.iq_m365_retrieval_consent_ref or "").strip()
            and approved_documents_configured(self.settings.iq_m365_retrieval_approved_documents)
        )
    
    async def _extract_ticker_from_text(self, text: str) -> Optional[str]:
        """
        Intelligently extract ticker symbol from text using LLM.
        Handles company names, ticker symbols, and various formats.
        
        Args:
            text: Input text that may contain a company name or ticker symbol
            
        Returns:
            Extracted ticker symbol or None
        """
        try:
            extraction_prompt = f"""Identify and extract the stock ticker symbol from the following user request.

User Request: "{text}"

Return only the ticker symbol in uppercase, or "NONE" if no company/ticker is mentioned.

Ticker:"""

            # GA stateless agent (fast role) built by the keyless Foundry/APIM factory
            ticker_agent = self.agent_factory.create_chat_agent("ticker_extraction")
            response = await ticker_agent.run([Message("user", [extraction_prompt])])

            # Extract ticker from response and clean it thoroughly
            raw_response = response.text.strip()
            # Remove any common prefixes/suffixes the LLM might add
            ticker = raw_response.upper().replace("TICKER:", "").replace("SYMBOL:", "").strip()
            
            # Additional cleanup: remove quotes, periods, or other punctuation
            ticker = ''.join(char for char in ticker if char.isalpha())
            
            # Validate response - typical US tickers are 1-5 characters
            if ticker and ticker != "NONE" and 1 <= len(ticker) <= 5:
                logger.info(
                    "LLM extracted ticker from text",
                    ticker=ticker,
                    input_length=len(text),
                )
                return ticker
            
            logger.info(
                "No valid ticker extracted by LLM", 
                input_length=len(text),
            )
            return None
            
        except Exception as e:
            logger.error("Failed to extract ticker using LLM", error_type=type(e).__name__, input_length=len(text))
            return None

    def _get_available_tools(self) -> List[str]:
        """Get list of all available tools across agents."""
        tools = []
        for agent_info in self.available_agents.values():
            tools.extend(agent_info["tools"])
        return list(set(tools))  # Deduplicate

    def _infer_agent_from_description(self, description: str) -> str:
        """Infer agent name from step description."""
        description_lower = description.lower()
        
        if any(keyword in description_lower for keyword in ["company", "profile", "overview"]):
            return "company"
        elif any(keyword in description_lower for keyword in ["sec", "filing", "10-k", "10-q"]):
            return "sec"
        elif any(keyword in description_lower for keyword in ["earnings", "transcript", "call"]):
            return "earnings"
        elif any(keyword in description_lower for keyword in ["fundamental", "ratio", "financial"]):
            return "fundamentals"
        elif any(keyword in description_lower for keyword in ["technical", "chart", "indicator"]):
            return "technicals"
        elif any(keyword in description_lower for keyword in ["forecast", "predict", "stock movement", "stock price"]):
            return "forecaster"
        elif any(keyword in description_lower for keyword in ["sentiment", "summarize", "summary"]):
            return "summarizer"
        elif any(keyword in description_lower for keyword in ["report", "research brief", "comprehensive analysis"]):
            return "report"
        
        return "generic"  # Fallback

    def _map_agent_name_to_type(self, agent_name: Optional[str]) -> AgentType:
        """Map agent name to AgentType enum."""
        if not agent_name:
            return AgentType.GENERIC
        
        # Normalize agent name: lowercase and remove _Agent suffix
        normalized = agent_name.lower().replace("_agent", "").strip()
        
        # Also handle common variations
        normalized = normalized.replace("earningcall", "earnings")
        
        mapping = {
            "company": AgentType.COMPANY,
            "sec": AgentType.SEC,
            "earnings": AgentType.EARNINGS,
            "fundamentals": AgentType.FUNDAMENTALS,
            "technicals": AgentType.TECHNICALS,
            "forecaster": AgentType.FORECASTER,
            "summarizer": AgentType.SUMMARIZER,
            "report": AgentType.REPORT,
            "planner": AgentType.PLANNER,
            "generic": AgentType.GENERIC
        }
        
        agent_type = mapping.get(normalized, AgentType.GENERIC)
        
        if agent_type == AgentType.GENERIC and agent_name:
            logger.warning(f"Unknown agent name '{agent_name}' (normalized: '{normalized}'), defaulting to GENERIC")
        
        return agent_type

    def _requires_multi_agent_collaboration(self, step: Step) -> bool:
        """
        Determine if a step requires multi-agent collaboration.
        
        Collaboration indicators:
        - Keywords like "compare", "synthesize", "integrate", "correlate"
        - Analysis requiring multiple perspectives
        
        Note: Report agent does NOT require collaboration - it synthesizes
        existing results from previous steps via messages.
        """
        action_lower = step.action.lower()
        
        collaboration_keywords = [
            "compare", "contrast", "integrate", "correlate",
            "combine", "merge", "cross-reference", "reconcile", "validate against"
        ]
        
        # Check if action requires collaboration (but not for report agent)
        if step.agent != AgentType.REPORT and any(keyword in action_lower for keyword in collaboration_keywords):
            return True
        
        return False

    def _select_collaborating_agents(self, step: Step) -> List[str]:
        """
        Select which agents should collaborate on a step.
        
        Strategy:
        - Always include the assigned agent
        - Add relevant agents based on step content
        - Limit to 2-4 agents for focused discussion
        """
        agents = [step.agent.value]  # Start with assigned agent
        action_lower = step.action.lower()
        
        # Add company agent for company-specific data
        if "company" in action_lower or "profile" in action_lower:
            if AgentType.COMPANY.value not in agents:
                agents.append(AgentType.COMPANY.value)
        
        # Add fundamentals for financial analysis
        if any(word in action_lower for word in ["financial", "ratio", "metric", "valuation"]):
            if AgentType.FUNDAMENTALS.value not in agents:
                agents.append(AgentType.FUNDAMENTALS.value)
        
        # Add report agent for synthesis tasks - but don't add if it's already the assigned agent
        if step.agent == AgentType.REPORT or "synthesize" in action_lower:
            # Report agent is already in the list from step.agent.value, so skip
            pass
        
        # Limit to 4 agents maximum
        return agents[:4]

