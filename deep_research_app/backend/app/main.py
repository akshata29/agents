"""
Deep Research Backend API

FastAPI backend for the Deep Research application on the GA Microsoft Agent Framework.
Provides REST and WebSocket endpoints for workflow execution, monitoring, and real-time updates.

Runtime seams (P02-T03):

* Models: ``ResearchRuntime`` over ``accelerator_common.foundry.FoundryRuntimeFactory`` - keyless,
  routed through the APIM AI gateway (the factory owns ``x-model-role`` and the stateless ``store=False``).
* Identity: bearer tokens validated by ``accelerator_common.identity`` (``app.auth``); every research
  run, document and session is owned by the caller and is only ever served back to that caller.
* State: ``ResearchRepository`` over the shared Cosmos store (no runtime container creation).
* Web search: Tavily stays an optional, explicit fallback; when it is not enabled the research runs on the
  uploaded documents and says so - it never substitutes canned results.
"""

import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Set
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, BackgroundTasks, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
import structlog
from dotenv import load_dotenv

# Load environment variables from backend/.env
backend_dir = Path(__file__).parent.parent
env_path = backend_dir / ".env"
if env_path.exists():
    load_dotenv(env_path)
    print(f"[INFO] Loaded environment from {env_path}")
else:
    print(f"[WARNING] No .env file found at {env_path}")

# Local MAF utilities (GA ``agent_framework`` under the hood)
from app.maf import (
    AgentRegistry,
    OrchestrationError,
    ResearchOrchestrator,
    Settings,
    init_observability,
)

# Identity, persistence and model seams
from app.auth import (
    assert_owner,
    authenticate_request_headers,
    current_principal,
    principal_user_id,
)
from app.models.persistence_models import (
    ResearchRun,
    is_valid_session_id,
    new_session_id,
    utc_now,
)
from app.persistence import PersistenceUnavailableError, ResearchRepository
from app.services.research_runtime import (
    ResearchConfigError,
    ResearchModelError,
    ResearchRuntime,
    parse_json_value,
)

# Import our advanced services
from app.services.advanced_prompting_service import AdvancedPromptingService

# Microsoft Agent Framework (GA) imports
from agent_framework import AgentResponse, AgentResponseUpdate
from accelerator_common.foundry import ModelRole
from accelerator_common.identity.credentials import build_async_credential

# Import services
from .services.tavily_search_service import (
    TavilySearchError,
    TavilySearchService,
    TavilyUnavailableError,
    ensure_source_dict,
    ensure_sources_dict,
)
from .services.export_service import get_export_service
from .services.file_handler import FileHandler
from .services.document_intelligence_service import DocumentIntelligenceService
from .services.document_research_service import DocumentResearchService
from .services.model_config_service import MODEL_CONFIGS_BY_DEPTH, ModelConfigService

# Import configuration
from .config.research_config import DEPTH_CONFIGS, DEPTH_PROMPTS

# Import validation service
from .services.research_validation import get_validator

# Import MAF workflow module
from . import maf_workflow

# Import advanced research techniques
from .advanced_research import (
    assess_source_quality,
    analyze_research_gaps, multi_perspective_analysis,
    fact_check_claims,
)
# Import routers
from app.routers import sessions
from app.routers import files as files_router

logger = structlog.get_logger(__name__)

# Global state (the lifespan wires these; routes check them before use)
agent_registry: Optional[AgentRegistry] = None
orchestrator: Optional[ResearchOrchestrator] = None
research_runtime: Optional[ResearchRuntime] = None
tavily_service: Optional[TavilySearchService] = None
repository: Optional[ResearchRepository] = None
active_executions: Dict[str, Dict[str, Any]] = {}
websocket_connections: Dict[str, List[WebSocket]] = {}  # execution_id -> sockets authenticated as that run's owner

# File handling services
file_handler: Optional[FileHandler] = None
doc_intelligence: Optional[DocumentIntelligenceService] = None
doc_research_service: Optional[DocumentResearchService] = None

#: Exceptions whose message is content-free by construction (type / status / configuration only), so it is
#: safe to show to the caller. Everything else is reported by exception type only - never ``str(exc)``,
#: which can echo prompts, queries, document text or service payloads.
_CONTENT_FREE_ERRORS = (
    ResearchConfigError,
    ResearchModelError,
    OrchestrationError,
    TavilyUnavailableError,
    TavilySearchError,
    maf_workflow.ResearchEvidenceError,
)


def _safe_error_text(exc: BaseException) -> str:
    """Caller-safe description of a failure (never user content, secrets or service payloads)."""
    if isinstance(exc, _CONTENT_FREE_ERRORS):
        return str(exc)
    return f"Research failed ({type(exc).__name__})"


def _owned_run_or_404(user_id: str, execution_id: str) -> Optional[Dict[str, Any]]:
    """The in-memory execution record when it belongs to ``user_id`` (404 for a missing or foreign one).

    ``None`` means "not active in this process" (look it up in persistence instead).
    """
    info = active_executions.get(execution_id)
    if info is None:
        return None
    owner = info.get("user_id")
    if not owner or owner != user_id:
        # Same answer as for a missing execution so existence is not revealed across users.
        raise HTTPException(status_code=404, detail="Execution not found")
    return info


async def _persisted_run_or_404(user_id: str, execution_id: str) -> ResearchRun:
    """Load a persisted run owned by ``user_id`` (404 when missing or owned by someone else)."""
    if repository is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    try:
        run = await repository.get_run(execution_id)
    except Exception as exc:  # noqa: BLE001 - surfaced as a typed, content-free 503
        logger.error("Failed to load research run", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="Research history is temporarily unavailable") from exc
    if run is None or not run.user_id or run.user_id != user_id:
        raise HTTPException(status_code=404, detail="Execution not found")
    return run


def _unsubscribe(execution_id: str, websocket: WebSocket) -> None:
    """Forget a socket that was subscribed to ``execution_id``."""
    sockets = websocket_connections.get(execution_id)
    if sockets and websocket in sockets:
        sockets.remove(websocket)
    if not sockets:
        websocket_connections.pop(execution_id, None)


async def broadcast_to_execution(execution_id: str, message: Dict[str, Any]) -> None:
    """Send ``message`` to the sockets of ``execution_id`` only (never to other executions or users)."""
    payload = sanitize_for_json(message)
    for ws in list(websocket_connections.get(execution_id, [])):
        try:
            await ws.send_json(payload)
        except Exception as exc:  # noqa: BLE001 - a dead socket must not fail the research run
            logger.warning("WebSocket send failed", execution_id=execution_id, error_type=type(exc).__name__)
            _unsubscribe(execution_id, ws)


_TERMINAL_STATUSES = ("success", "completed", "failed", "cancelled")


def _deployment_catalog() -> List[Dict[str, Any]]:
    """The chat-model catalog offered to the UI: one entry per distinct accelerator role alias.

    The aliases are the gateway deployment aliases served by ``ResearchRuntime.aliases`` (planner, specialist,
    synthesizer, fast, router). This is not a listing of an Azure OpenAI account: no management-plane call and no key.
    """
    if research_runtime is None:
        return []
    catalog: List[Dict[str, Any]] = []
    seen: set = set()
    for role, alias in research_runtime.aliases.items():
        alias = (alias or "").strip()
        if not alias or alias in seen:
            continue
        seen.add(alias)
        catalog.append(
            {
                "deployment_name": alias,
                "model_name": alias,
                "model_version": None,
                "model_type": "chat",
                "role": role,
            }
        )
    return catalog


# Helper function to prepare document context
async def prepare_document_context(document_ids: List[str], user_id: str) -> Optional[Dict[str, Any]]:
    """Prepare document context for research from the caller's selected document IDs.

    Only documents owned by ``user_id`` are read; any other id is treated exactly like a missing document.
    """
    if not document_ids or not doc_research_service:
        return None

    try:
        logger.info("Preparing document context", document_count=len(document_ids))

        # Get document statistics
        stats = await doc_research_service.get_document_stats(document_ids, user_id)

        # Retrieve all document content
        document_sources: List[Dict[str, Any]] = []
        document_context_parts: List[str] = []

        for doc_id in document_ids:
            doc_source = await doc_research_service._get_document_source(doc_id, "", user_id)
            if doc_source:
                document_sources.extend(ensure_sources_dict(doc_source["sources"]))
                document_context_parts.append(doc_source["context"])

        # Combine document context
        document_context = "\n\n---\n\n".join(document_context_parts) if document_context_parts else ""
        logger.info(
            "Document context prepared",
            total_documents=len(document_ids),
            total_pages=stats.get("total_pages", 0),
            total_words=stats.get("total_words", 0),
            context_length=len(document_context),
        )

        return {
            "document_context": document_context,
            "document_sources": document_sources,
            "document_stats": stats,
            "documents_requested": len(document_ids),
            "documents_loaded": len(document_context_parts),
        }

    except Exception as e:
        logger.error("Failed to prepare document context", error_type=type(e).__name__)
        return None


# Serialization helpers
def sanitize_for_json(value: Any) -> Any:
    """Recursively convert values into JSON-serializable structures."""
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for key, item in value.items():
            if key == "raw_response":
                continue
            cleaned[key] = sanitize_for_json(item)
        return cleaned

    if isinstance(value, (list, tuple, set)):
        return [sanitize_for_json(item) for item in value]

    if isinstance(value, (AgentResponse, AgentResponseUpdate)):
        for method_name in ("to_dict", "model_dump", "dict"):
            method = getattr(value, method_name, None)
            if callable(method):
                return sanitize_for_json(method())
        return str(value)

    if hasattr(value, "isoformat") and callable(getattr(value, "isoformat")):
        try:
            return value.isoformat()
        except Exception:
            return str(value)

    if isinstance(value, (str, int, float, bool)) or value is None:
        return value

    return str(value)


# Research agents are built on the GA ``Agent`` through ``ResearchRuntime`` (see ``setup_research_agents``).
# The retired per-agent classes that called a raw API-key model client were removed.

#: Shown to the model (and so to the reader) when a documents-only run has no web search results.
_NO_WEB_CONTEXT = "No web search results are available for this run (the web search fallback is not enabled)."

#: Registered research agents: (registry id, display name, description, model role, system prompt, max_tokens).
#: The roles mirror ``maf_workflow.StageRoles`` so the code pipeline and the graph use the same model pools. The
#: writer/editor budget (4000, which the shared reasoning-model rule floors/multiplies for gpt-5 class models) matches
#: the graph's synthesizer/reviewer; the retired agents capped them at 2000, too small for a 3,000-6,000 word report.
_RESEARCH_AGENT_SPECS = (
    (
        "planner",
        "Research Planner",
        "AI agent that creates comprehensive research plans",
        ModelRole.PLANNER,
        "You are an expert research planner. Create detailed, actionable research plans.",
        2000,
    ),
    (
        "writer",
        "Report Writer",
        "AI agent that writes research reports",
        ModelRole.SYNTHESIZER,
        "You are an expert research writer. Create clear, comprehensive reports.",
        4000,
    ),
    (
        "reviewer",
        "Report Editor",
        "AI agent that enhances and refines research reports",
        ModelRole.SYNTHESIZER,
        "You are an expert research editor. Your job is to take research content and enhance it - improve "
        "clarity, fix formatting, ensure logical flow, add structure, but PRESERVE all the research findings "
        "and content. Return the IMPROVED REPORT, not feedback on it.",
        4000,
    ),
    (
        "summarizer",
        "Executive Summarizer",
        "AI agent that extracts key insights and creates executive summary",
        ModelRole.SPECIALIST,
        "You are an expert at extracting key insights from research reports and creating compelling executive "
        "summaries. Return a concise 2-3 paragraph executive summary of the KEY FINDINGS, not meta-commentary "
        "about the report quality.",
        2000,
    ),
)


async def setup_research_agents(agent_registry: AgentRegistry, runtime: ResearchRuntime) -> None:
    """Register the GA research agents (planner, writer, reviewer, summarizer) in the registry.

    They are built through :class:`ResearchRuntime`: keyless, routed through the APIM AI gateway, tagged with
    their model role by the shared factory. There is no API-key client and no retired ``BaseAgent`` subclass.
    Web research and document grounding are done by the workflow executors and by the code pipeline's
    per-query loop with real Tavily / uploaded-document evidence, not by a registered agent.
    """
    logger.info("Setting up research agents")

    for agent_id, display_name, description, role, system_prompt, max_tokens in _RESEARCH_AGENT_SPECS:
        try:
            agent = runtime.build_agent(
                role,
                name=display_name,
                instructions=system_prompt,
                temperature=0.7,
                max_tokens=max_tokens,
            )
            await agent_registry.register_agent(agent_id, agent, tags=(role.value,), description=description)
            logger.info("Registered agent", agent_id=agent_id)
        except ValueError:
            logger.info("Agent already registered", agent_id=agent_id)

    logger.info("Research agents setup complete")


async def execute_research_programmatically(
    agent_registry: AgentRegistry,
    orchestrator_instance: ResearchOrchestrator,
    execution_id: str,
    topic: str,
    depth: str,
    max_sources: int,
    include_citations: bool,
    document_context_data: Optional[Dict[str, Any]] = None,
    model_deployment: Optional[str] = None
) -> Dict[str, Any]:
    """Execute research using programmatic orchestration with native MAF builders.

    This implementation now relies on the local ``app.maf`` orchestrator to
    orchestrate sequential and concurrent phases without the legacy shim classes.

    Args:
        document_context_data: Optional document context with document_context,
            document_sources, and document_stats
    """
    results = {}
    
    # Extract document context if available
    document_context = ""
    document_sources = []
    has_documents = False
    
    if document_context_data:
        document_context = document_context_data.get("document_context", "")
        document_sources = document_context_data.get("document_sources", [])
        has_documents = len(document_context) > 0
        logger.info(
            "Research will include document context",
            doc_words=document_context_data.get("document_stats", {}).get("total_words", 0),
            doc_pages=document_context_data.get("document_stats", {}).get("total_pages", 0)
        )
    
    try:
        # ============================================================
        # PHASE 4: Model Selection by Depth
        # ============================================================
        # The selectable "deployments" are the accelerator's role aliases served through the APIM AI gateway
        # (``ResearchRuntime.aliases``): no management-plane listing, no key.
        if research_runtime is None:
            raise ResearchConfigError("Model access is not configured: the research runtime is not initialised.")

        config_service = ModelConfigService(available_deployments=_deployment_catalog())
        model_config = config_service.get_model_config_for_depth(depth)
        logger.info(
            "Model selected for depth",
            depth=depth,
            model=model_config.model_name,
            deployment=model_config.deployment_name,
            temperature=model_config.temperature,
            max_tokens=model_config.max_tokens,
        )

        # Allow frontend to override model selection
        if model_deployment and model_deployment != model_config.deployment_name:
            logger.info(
                "User override: using the selected model deployment",
                selected=model_deployment,
                default=model_config.deployment_name,
            )
            model_config.deployment_name = model_deployment

        # Fail fast, before any model call, when there is nothing to ground the research in: uploaded documents
        # and/or the real (optional) Tavily web fallback. The run never answers from model memory alone.
        web_available = bool(tavily_service and tavily_service.available)
        if not has_documents and not web_available:
            reason = tavily_service.unavailable_reason if tavily_service is not None else "no web search service is configured"
            raise maf_workflow.ResearchEvidenceError(
                "No evidence source is available for this research run: upload documents, or enable the "
                f"web search fallback ({reason})."
            )
        
        # Get depth configuration
        depth_config = DEPTH_CONFIGS.get(depth, DEPTH_CONFIGS["comprehensive"])
        logger.info(f"🎯 Research depth: {depth}", config=depth_config)
        
        # Override max_sources with depth-specific value
        max_sources = depth_config["max_sources"]
        num_aspects = depth_config["research_aspects"]
        
        # Get depth-specific prompts
        planner_prompt_template = DEPTH_PROMPTS[depth]["planner"]
        writer_instructions = DEPTH_PROMPTS[depth]["writer"]
        
        # Leverage local MAF patterns
        # Phase 1: Sequential Planning using sequential workflow
        logger.info("Code-based execution: Phase 1 - Sequential Planning (sequential workflow)")
        logger.info("sequential_task_start", phase=1, task="planning", agent="planner")

        # Update progress: Phase 1 starting
        if execution_id in active_executions:
            active_executions[execution_id]["current_task"] = f"Phase 1: Research Planning ({depth} mode)"
            active_executions[execution_id]["progress"] = 10.0
            active_executions[execution_id]["completed_tasks"] = []

        # Use depth-specific planning prompt
        planner_prompt = planner_prompt_template.format(topic=topic)
        planner_prompt += f"\n\nTarget: {depth_config['detail_level']} analysis"
        planner_prompt += f"\nMax sources: {max_sources}"
        planner_prompt += f"\nReport length: {depth_config['report_min_words']}-{depth_config['report_max_words']} words"

        planning_context = await orchestrator_instance.execute(
            task=planner_prompt,
            pattern="sequential",
            agents=["planner"],
            metadata={
                "name": "research_planning",
                "description": f"Create {depth_config['detail_level']} research plan",
                "config": {"preserve_context": True},
            },
        )

        # Extract research plan with better error handling
        research_plan = ""
        if planning_context and planning_context.result:
            logger.info(
                f"Planning context result structure: {planning_context.result.keys() if isinstance(planning_context.result, dict) else type(planning_context.result)}"
            )

            # Try summary field first (it contains the complete response)
            if "summary" in planning_context.result:
                research_plan = planning_context.result.get("summary", "")
            # Try results list (contains agent responses)
            elif "results" in planning_context.result:
                responses = planning_context.result.get("results", [])
                if responses and len(responses) > 0:
                    # Results is a list of dicts with 'agent' and 'content' keys
                    research_plan = responses[0].get("content", "")
            # Try direct content field
            elif "content" in planning_context.result:
                research_plan = planning_context.result.get("content", "")

            if not research_plan:
                logger.warning(
                    f"⚠️ No research plan content found. Full result keys: {planning_context.result.keys()}"
                )
        else:
            logger.warning("⚠️ Planning context or result is None")

        results["research_plan"] = research_plan
        logger.info(
            "sequential_task_completed", phase=1, task="planning", result_length=len(str(research_plan))
        )

        # Update progress: Phase 1 complete
        if execution_id in active_executions:
            active_executions[execution_id]["current_task"] = "Phase 2: Concurrent Investigation"
            active_executions[execution_id]["progress"] = 35.0
            active_executions[execution_id]["completed_tasks"].append("Phase 1: Planning")
        
        # Phase 2: Multi-Query Research Execution (Deep Research Pattern)
        logger.info("Code-based execution: Phase 2 - Multi-Query Deep Research")
        logger.info("deep_research_start", phase=2, depth=depth, max_sources=max_sources, web_search=web_available)
        
        # Evidence for this phase: the real Tavily fallback (only when it is configured and permitted) and/or the
        # uploaded documents. ``tavily_service`` is the application-wide service; there is no per-run client and
        # no API key is read here.

        # Calculate queries per aspect based on depth
        # Total sources = queries_per_aspect * results_per_query * num_aspects
        # Example: exhaustive (50 sources) = 5 queries * 2 results * 5 aspects = 50 sources
        queries_per_aspect_map = {
            "quick": 1,      # 1 query * 5 results * 2 aspects = 10 sources
            "standard": 2,   # 2 queries * 3 results * 3 aspects = 18 sources  
            "comprehensive": 2,  # 2 queries * 5 results * 5 aspects = 50 sources
            "exhaustive": 2  # 2 queries * 5 results * 5 aspects = 50 sources
        }
        
        results_per_query_map = {
            "quick": 5,
            "standard": 3,
            "comprehensive": 5,
            "exhaustive": 5
        }
        
        queries_per_aspect = queries_per_aspect_map.get(depth, 2)
        results_per_query = results_per_query_map.get(depth, 5)
        
        # Define research aspects based on depth
        all_research_aspects = [
            ("core_concepts", "Core concepts and fundamental definitions", "Research the core concepts, fundamental definitions, and basic principles. Focus on authoritative sources."),
            ("current_state", "Current state and recent developments", "Investigate the current state, recent developments, and latest trends. Focus on publications from the last 2-3 years."),
            ("applications", "Practical applications and use cases", "Research practical applications, use cases, and real-world implementations. Include examples and case studies."),
            ("challenges", "Challenges and limitations", "Investigate the challenges, limitations, criticisms, and potential risks. Include counterarguments."),
            ("future_trends", "Future trends and predictions", "Research future trends, predictions, and emerging directions. Focus on expert opinions and forecasts.")
        ]
        
        # Select aspects based on depth
        research_aspects = all_research_aspects[:num_aspects]
        logger.info(f"🔬 Executing {num_aspects} research aspects with {queries_per_aspect} queries each")
        
        # Generate queries for each aspect using AI
        async def generate_queries_for_aspect(aspect_key: str, aspect_title: str, aspect_description: str):
            """Generate multiple search queries for a research aspect."""
            logger.info("Generating queries for aspect", aspect=aspect_key)

            fallback_queries = [topic + " " + aspect_title]
            if not web_available:
                # Documents-only run: there is nothing to search, so one focused pass per aspect over the uploaded
                # documents replaces the web-query fan-out (and its model call).
                return (aspect_key, aspect_title, fallback_queries)
            
            query_generation_prompt = f"""Generate {queries_per_aspect} specific, focused search queries to research the following aspect of "{topic}":

Aspect: {aspect_title}
Description: {aspect_description}

Requirements:
- Each query should be specific and searchable (under 300 characters)
- Queries should cover different angles of this aspect
- Make queries focused enough to get quality results
- Return ONLY a JSON array of query strings, nothing else

Example format:
["query 1", "query 2"]
"""
            
            # NOTE: Use the outer research_runtime and model_config from execute_research_programmatically scope
            queries_text = await research_runtime.ask(
                research_runtime.role_for_deployment(model_config.deployment_name),
                name="Query Generator",
                instructions="You are a research query generator. Return only valid JSON.",
                prompt=query_generation_prompt,
                purpose="Generate search queries",
                temperature=model_config.temperature,
                max_tokens=500,  # Keep lower for query generation
            )
            
            # Parse JSON (tolerates code fences / surrounding prose)
            try:
                queries = parse_json_value(queries_text)
            except ValueError:
                queries = None
            if not isinstance(queries, list):
                queries = fallback_queries
            queries = [str(q).strip() for q in queries if isinstance(q, (str, int, float)) and str(q).strip()]
            if not queries:
                queries = fallback_queries
            
            return (aspect_key, aspect_title, queries[:queries_per_aspect])
        
        # Generate all queries
        all_aspect_queries = await asyncio.gather(
            *[generate_queries_for_aspect(key, title, desc) for key, title, desc in research_aspects],
            return_exceptions=True
        )
        
        # Execute searches and aggregate findings
        aggregated_findings = {}
        research_warnings: List[str] = []
        
        for aspect_data in all_aspect_queries:
            if isinstance(aspect_data, Exception):
                logger.error("Query generation failed", error_type=type(aspect_data).__name__)
                continue
            
            aspect_key, aspect_title, queries = aspect_data
            aspect_findings = []
            aspect_sources = []
            
            logger.info(f"🔍 Researching {aspect_key} with {len(queries)} queries")
            
            for query_idx, query in enumerate(queries):
                try:
                    # Real Tavily search when the web fallback is available; otherwise an explicit note (the uploaded
                    # documents below are then the only evidence) - never a canned or replayed result.
                    if web_available:
                        search_results = await tavily_service.search_and_format(
                            query=query,
                            research_goal=aspect_title,
                            max_results=results_per_query
                        )
                        context = search_results["context"]
                        sources = search_results["sources"]
                    else:
                        context = _NO_WEB_CONTEXT
                        sources = []

                    if not sources and not has_documents:
                        # Nothing was retrieved and there are no uploaded documents: skip the query instead of asking
                        # the model to answer without evidence (the graph engine applies the same rule).
                        research_warnings.append(
                            f"{aspect_key}: query {query_idx + 1} produced no evidence and was skipped"
                        )
                        continue
                    
                    logger.info("Search returned sources", sources_count=len(sources), query_chars=len(query))
                    
                    # Combine web search context with document context
                    combined_context = context
                    if has_documents and document_context:
                        combined_context = f"""## Uploaded Research Documents

{document_context}

---

## Web Search Results

{context}"""
                        logger.info("📄 Combined document and web context for query")
                    
                    # Create synthesis prompt (with Chain-of-Thought for exhaustive)
                    if depth == "exhaustive":
                        # Use Chain-of-Thought prompting for deeper analysis
                        prompting_service = AdvancedPromptingService()
                        synthesis_prompt = prompting_service.get_chain_of_thought_prompt(
                            topic=topic,
                            query=query,
                            context=combined_context,  # Use combined context
                            prompt_type="synthesis"
                        )
                        logger.info("Using Chain-of-Thought prompting for query", aspect=aspect_key)
                    else:
                        # Standard synthesis for other depths
                        source_types = "web search results"
                        if has_documents:
                            source_types = "uploaded research documents and web search results"
                        
                        synthesis_prompt = f"""Based on the following {source_types} for "{query}":

<CONTEXT>
{combined_context}
</CONTEXT>

Extract key learnings and insights. Be concise but information-dense.
Include citations using [1], [2] format from the context above.
Focus on factual information, metrics, and specific details.
{"Pay special attention to insights from uploaded documents." if has_documents else ""}"""
                    
                    # NOTE: Use the outer research_runtime and model_config from execute_research_programmatically scope
                    
                    # Synthesize findings
                    findings = await research_runtime.ask(
                        research_runtime.role_for_deployment(model_config.deployment_name),
                        name="Research Synthesizer",
                        instructions="You are an expert researcher who synthesizes information from sources with proper citations.",
                        prompt=synthesis_prompt,
                        purpose="Synthesize research findings",
                        temperature=model_config.temperature,
                        max_tokens=model_config.max_tokens,
                    )
                    
                    aspect_findings.append(f"Query: {query}\n{findings}")
                    aspect_sources.extend(sources)
                    
                    logger.info("Query completed", query_index=query_idx + 1, query_count=len(queries), sources_count=len(sources))
                    
                except Exception as e:
                    # Content-free: only the failure type is logged/recorded (never the query, the sources or the
                    # service payload), and a failed query contributes no pseudo-evidence to the report.
                    logger.error("Research query failed", aspect=aspect_key, query_index=query_idx + 1, error_type=type(e).__name__)
                    research_warnings.append(f"{aspect_key}: query {query_idx + 1} failed ({type(e).__name__})")
            
            # Aggregate findings for this aspect
            aggregated_findings[aspect_key] = {
                "title": aspect_title,
                "findings": "\n\n".join(aspect_findings),
                "sources": aspect_sources,  # Store actual sources, not just count
                "sources_count": len(aspect_sources)
            }
            
            logger.info(f"✅ Aspect {aspect_key} completed", 
                       total_sources=len(aspect_sources),
                       aspect_sources_details=f"{len(aspect_sources)} sources collected")
        
        # Nothing was learned (every aspect or query failed): stop here instead of asking the writer to invent a report.
        if not any(data["findings"].strip() for data in aggregated_findings.values()):
            raise maf_workflow.ResearchEvidenceError(
                "No research findings could be produced for any research aspect"
            )
        if research_warnings:
            results["research_warnings"] = research_warnings

        # Store aggregated findings in results
        for key, data in aggregated_findings.items():
            results[key] = data["findings"]
        
        # Collect all sources (web + documents)
        all_web_sources = []
        for data in aggregated_findings.values():
            all_web_sources.extend(data["sources"])
        
        # Add document sources to results
        if has_documents and document_sources:
            results["document_sources"] = document_sources
            results["total_document_sources"] = len(document_sources)
            logger.info(f"📄 Added {len(document_sources)} document sources to results")
        
        # Update progress: Phase 2 complete
        total_sources_count = len(all_web_sources) + len(document_sources)
        if execution_id in active_executions:
            active_executions[execution_id]["current_task"] = "Phase 3: Synthesizing Findings"
            active_executions[execution_id]["progress"] = 50.0
            active_executions[execution_id]["completed_tasks"] = [
                "Phase 1: Research Planning",
                f"Phase 2: Deep Research ({total_sources_count} sources: {len(all_web_sources)} web + {len(document_sources)} documents)"
            ]
        
        # Phase 3-6: Sequential Processing using sequential workflow
        logger.info("Code-based execution: Phase 3-6 - Sequential Processing (sequential workflow)")
        logger.info("sequential_task_start", phase=3, task="synthesis_validation_finalization", agents=["writer", "reviewer", "summarizer"])
        
        # Build comprehensive context for remaining phases with depth-specific instructions
        research_sections = []
        all_sources = []
        
        for key in aggregated_findings.keys():
            if key in results:
                section_title = aggregated_findings[key]["title"]
                sources_count = aggregated_findings[key]["sources_count"]
                research_sections.append(f"{section_title} ({sources_count} sources):\n{results[key]}\n")
                # Collect all sources
                aspect_sources_list = aggregated_findings[key].get("sources", [])
                logger.info(f"📋 Collecting sources for {key}: {len(aspect_sources_list)} sources")
                all_sources.extend(aspect_sources_list)
        
        logger.info(f"📚 Total sources collected from all aspects: {len(all_sources)}")
        
        # Deduplicate sources by URL (normalised to plain dicts: JSON-safe and uniform for validation and export)
        unique_sources = []
        seen_urls = set()
        for source in all_sources:
            normalized_source = ensure_source_dict(source)
            source_url = normalized_source.get("url", "")
            if source_url and source_url not in seen_urls:
                unique_sources.append(normalized_source)
                seen_urls.add(source_url)
        
        logger.info(f"🔗 After deduplication: {len(unique_sources)} unique sources")
        
        # ============================================================
        # EXHAUSTIVE MODE: Multi-Pass Refinement with Gap Analysis
        # ============================================================
        if depth == "exhaustive" and depth_config.get("synthesis_iterations", 1) > 1:
            logger.info("🔄 EXHAUSTIVE MODE: Starting multi-pass refinement")
            
            num_iterations = depth_config["synthesis_iterations"]
            iteration_findings = []
            iteration_sources = list(unique_sources)  # Start with deduplicated sources
            
            for iteration in range(1, num_iterations):
                logger.info(f"📊 Refinement Iteration {iteration}/{num_iterations-1}")
                
                # Update progress
                if execution_id in active_executions:
                    active_executions[execution_id]["current_task"] = f"Iteration {iteration}: Gap Analysis"
                    active_executions[execution_id]["progress"] = 50.0 + (iteration / num_iterations) * 20.0
                
                # Synthesize current findings for gap analysis
                current_findings = "\n\n".join([results.get(key, "") for key in aggregated_findings.keys()])
                
                # Analyze gaps
                gap_analysis_result = await analyze_research_gaps(
                    topic=topic,
                    iteration=iteration,
                    previous_findings=current_findings,
                    previous_sources=iteration_sources,
                    runtime=research_runtime,
                    model=model_config.deployment_name
                )
                
                iteration_findings.append({
                    "iteration": iteration,
                    "gap_analysis": gap_analysis_result["gap_analysis"],
                    "source_quality": gap_analysis_result["source_quality"]
                })
                
                logger.info(
                    f"Gap analysis iteration {iteration}",
                    source_tiers=gap_analysis_result["source_quality"]
                )
                
                # Extract recommended queries from gap analysis
                gap_text = gap_analysis_result["gap_analysis"]
                if web_available and "RECOMMENDED_QUERIES:" in gap_text:
                    # Simple extraction - in production would use more robust parsing
                    queries_section = gap_text.split("RECOMMENDED_QUERIES:")[1]
                    if "SOURCE_QUALITY_NEEDS:" in queries_section:
                        queries_section = queries_section.split("SOURCE_QUALITY_NEEDS:")[0]
                    
                    # Execute additional searches based on gap analysis
                    logger.info(f"🔍 Iteration {iteration}: Executing gap-filling searches")
                    
                    # Parse queries (simplified - assumes bullet format)
                    gap_queries = [
                        line.strip().lstrip('-').strip() 
                        for line in queries_section.split('\n') 
                        if line.strip() and line.strip().startswith('-')
                    ][:3]  # Limit to 3 queries per iteration
                    
                    for gap_query in gap_queries:
                        if gap_query:
                            try:
                                # ``search_and_format`` returns a dict (context, sources, ...), not a tuple
                                gap_result = await tavily_service.search_and_format(
                                    gap_query,
                                    research_goal="Gap filling",
                                    max_results=3
                                )
                                gap_sources = gap_result["sources"]
                                iteration_sources.extend(gap_sources)
                                logger.info("Gap search completed", query_chars=len(gap_query), sources_count=len(gap_sources))
                            except Exception as e:
                                logger.error("Gap search failed", query_chars=len(gap_query), error_type=type(e).__name__)
                
                # Update progress
                if execution_id in active_executions:
                    active_executions[execution_id]["current_task"] = f"Iteration {iteration}: Additional Research"
                    active_executions[execution_id]["progress"] = 50.0 + ((iteration + 0.5) / num_iterations) * 20.0
            
            # Deduplicate iteration sources
            unique_iteration_sources = []
            seen_urls = set()
            for source in iteration_sources:
                normalized_source = ensure_source_dict(source)
                source_url = normalized_source.get("url", "")
                if source_url and source_url not in seen_urls:
                    unique_iteration_sources.append(normalized_source)
                    seen_urls.add(source_url)
            
            # Replace unique_sources with refined sources
            unique_sources = unique_iteration_sources
            
            # Store iteration details in results
            results["refinement_iterations"] = iteration_findings
            results["total_iterations"] = num_iterations
            
            logger.info(
                "✅ Multi-pass refinement completed",
                iterations=num_iterations - 1,
                final_sources=len(unique_sources)
            )
            
            # Update progress
            if execution_id in active_executions:
                active_executions[execution_id]["completed_tasks"].append(
                    f"Multi-pass Refinement ({num_iterations-1} iterations, {len(unique_sources)} total sources)"
                )
        
        # Report sources = the retrieved web sources plus the uploaded documents provided as evidence. A documents-only
        # run therefore still ends with a real, source-linked list; nothing is invented (entries come only from what was
        # actually retrieved or uploaded), and uploaded-document text is never copied into the run record.
        report_sources: List[Dict[str, Any]] = [
            {**maf_workflow.public_source(source), "content": source.get("content", "")}
            for source in unique_sources
        ]
        if has_documents:
            report_sources.extend(
                {**maf_workflow.public_source(source), "content": ""}
                for source in ensure_sources_dict(document_sources)
            )
        
        # Format sources list
        sources_list = "\n".join([
            f"[{idx+1}] {source['title']}\n    {source['url']}"
            for idx, source in enumerate(report_sources)
        ])
        
        logger.info(f"📝 Formatted {len(report_sources)} sources for context")
        
        comprehensive_context = f"""Research Topic: {topic}

Research Depth: {depth} ({depth_config['detail_level']} analysis)
Target Length: {depth_config['report_min_words']}-{depth_config['report_max_words']} words

Research Plan:
{research_plan}

Research Findings:
{"".join(research_sections)}

Sources ({len(report_sources)} total):
{sources_list}

==============================================
INSTRUCTIONS FOR WRITER AGENT (FIRST AGENT):
==============================================
{writer_instructions}

YOUR TASK: Write the COMPLETE, FULL-LENGTH RESEARCH REPORT about "{topic}" using the research findings above.

CRITICAL REQUIREMENTS:
1. Write a FULL REPORT of {depth_config['report_min_words']}-{depth_config['report_max_words']} words
2. DO NOT write just a summary - write the ENTIRE comprehensive report
3. Include ALL sections specified in the structure above
4. Each section should be substantive and detailed
5. Use the research findings provided to populate each section
6. Include analysis, evidence, examples, and insights
7. Write in a scholarly, professional tone

MANDATORY SOURCES SECTION:
You MUST include a complete "## Sources" or "## References" section at the END of your report.
List ALL {len(report_sources)} sources provided above using this exact format:

## Sources

[1] Source Title
    URL

[2] Source Title  
    URL

(etc. for all {len(report_sources)} sources)

DO NOT skip the sources section. It is MANDATORY.

==============================================
INSTRUCTIONS FOR EDITOR AGENT (SECOND AGENT):
==============================================
Take the research report from the writer and enhance it - improve clarity, structure, and flow while preserving all content.
Return the ENHANCED REPORT, not commentary about it.
CRITICAL: The Sources/References section MUST be preserved in full. Do not remove or modify the sources.

INSTRUCTIONS FOR SUMMARIZER AGENT:
Extract and present the key findings from the research report in a concise executive summary.
Return the SUMMARY OF FINDINGS, not an evaluation of report quality."""
        
        logger.info(f"📤 Sending context to agents with {len(report_sources)} sources in Sources section")
        logger.info(f"📊 Context length: {len(comprehensive_context)} characters")
        
        logger.info("🚀 Executing sequential synthesis pipeline (writer → reviewer → summarizer)...")
        final_context = await orchestrator_instance.execute(
            task=comprehensive_context,
            pattern="sequential",
            agents=["writer", "reviewer", "summarizer"],
            metadata={
                "name": "synthesis_validation_finalization",
                "description": f"Sequential synthesis ({depth} depth), validation, and summarization",
                "config": {"preserve_context": True, "fail_fast": False},
            },
        )
        logger.info("✅ Sequential execution completed")
        
        # Extract results from sequential execution with better error handling
        if final_context and final_context.result:
            logger.info(f"Final context result structure: {final_context.result.keys() if isinstance(final_context.result, dict) else type(final_context.result)}")
            
            # Log the structure only (never the generated report content)
            logger.info(f"📋 Full final_context.result keys: {list(final_context.result.keys()) if isinstance(final_context.result, dict) else 'Not a dict'}")
            if isinstance(final_context.result, dict) and "results" in final_context.result:
                logger.info(f"📋 Number of agent responses: {len(final_context.result['results'])}")
                for idx, resp in enumerate(final_context.result["results"]):
                    agent_name = resp.get("agent", f"agent_{idx}")
                    content_length = len(resp.get("content", ""))
                    logger.info(f"  Agent {idx} ({agent_name}): {content_length} chars")
            
            # Priority: Use individual agent results (more granular)
            if "results" in final_context.result:
                responses = final_context.result["results"]
                logger.info(f"Got {len(responses)} responses from final phases")
                
                # Extract the individual agent responses BY AGENT ID: the orchestrator drops blank outputs, so a
                # position-based lookup could hand the editor's slot to the summariser's text.
                outputs = {resp.get("agent"): resp.get("content", "") for resp in responses}
                
                writer_output = outputs.get("writer", "")
                if writer_output:
                    results["draft_report"] = writer_output
                    logger.info(f"📝 Writer output: {len(writer_output)} characters")
                
                reviewer_output = outputs.get("reviewer", "")
                if reviewer_output:
                    # Reviewer enhances the report, this should be the final version
                    results["final_report"] = reviewer_output
                    logger.info(f"✨ Reviewer output (final): {len(reviewer_output)} characters")

                summarizer_output = outputs.get("summarizer", "")
                if summarizer_output:
                    results["executive_summary"] = summarizer_output
                    logger.info(f"📊 Summarizer output: {len(summarizer_output)} characters")
                
                # If reviewer didn't produce output, use writer's draft as final
                if "final_report" not in results and "draft_report" in results:
                    results["final_report"] = results["draft_report"]
                    logger.warning("⚠️ No reviewer output, using draft as final report")
                
                logger.info("sequential_phases_completed", phases=[3, 4, 5], 
                           draft_length=len(results.get("draft_report", "")),
                           final_length=len(results.get("final_report", "")),
                           summary_length=len(results.get("executive_summary", "")))
            
            # Fallback: Use summary field only if no individual results
            elif "summary" in final_context.result:
                final_summary = final_context.result.get("summary", "")
                logger.warning(f"⚠️ No individual results, using summary field ({len(final_summary)} chars)")
                results["draft_report"] = final_summary
                results["final_report"] = final_summary
                results["executive_summary"] = final_summary
            
            else:
                logger.warning(f"⚠️ No 'results' or 'summary' key in final_context.result. Keys: {final_context.result.keys()}")
        else:
            logger.warning("⚠️ Final context or result is None")

        # No report is a failure, never a blank or canned report.
        if not (results.get("final_report") or "").strip():
            raise ResearchModelError("The writer/editor pipeline produced no report")

        def _guarantee_sources(report_key: str) -> None:
            """Keep the report source-linked: rebuild the Sources section from the real sources if a pass dropped it."""
            text = results.get(report_key)
            if text and report_sources:
                results[report_key], _ = maf_workflow.ensure_sources_section(text, report_sources)

        _guarantee_sources("draft_report")
        _guarantee_sources("final_report")
        
        # Update progress: All phases complete
        if execution_id in active_executions:
            active_executions[execution_id]["current_task"] = None
            active_executions[execution_id]["progress"] = 90.0
            active_executions[execution_id]["completed_tasks"] = [
                "Phase 1: Research Planning (sequential)",
                f"Phase 2: Multi-Query Deep Research ({len(unique_sources)} unique sources)",
                "Phase 3-6: Synthesis, Validation, Finalization, Summarization (sequential)"
            ]
        
        # ============================================================
        # ADVANCED AI: Self-Refinement Loop (Comprehensive/Exhaustive)
        # ============================================================
        prompting_service = AdvancedPromptingService()
        
        if prompting_service.should_use_refinement(depth):
            refinement_iterations = prompting_service.get_refinement_iterations(depth)
            logger.info(f"🔄 Starting Self-Refinement Loop: {refinement_iterations} iterations")
            
            final_report = results.get("final_report", results.get("draft_report", ""))
            
            if final_report:
                for iteration in range(refinement_iterations):
                    logger.info(f"🔄 Refinement Iteration {iteration + 1}/{refinement_iterations}")
                    
                    if execution_id in active_executions:
                        active_executions[execution_id]["current_task"] = f"Self-Refinement {iteration + 1}/{refinement_iterations}"
                        active_executions[execution_id]["progress"] = 90.0 + (iteration / refinement_iterations) * 5.0
                    
                    # Step 1: Critique the current draft
                    critique_prompt = prompting_service.get_critique_prompt(final_report)
                    refinement_role = research_runtime.role_for_deployment(model_config.deployment_name)
                    
                    critique = await research_runtime.ask(
                        refinement_role,
                        name="Research Critic",
                        instructions="You are an expert research critic providing detailed, constructive feedback.",
                        prompt=critique_prompt,
                        purpose="Critique the research report",
                        temperature=model_config.temperature,
                        max_tokens=model_config.max_tokens // 2,  # Use half tokens for critique
                    )
                    logger.info(f"📝 Critique generated: {len(critique)} characters")
                    
                    # Step 2: Generate improvement suggestions
                    improvement_prompt = prompting_service.get_improvement_prompt(final_report, critique)
                    
                    improvements = await research_runtime.ask(
                        refinement_role,
                        name="Research Improvement Strategist",
                        instructions="You are a research improvement strategist providing actionable enhancement plans.",
                        prompt=improvement_prompt,
                        purpose="Plan research report improvements",
                        temperature=model_config.temperature,
                        max_tokens=model_config.max_tokens // 2,
                    )
                    logger.info(f"💡 Improvements suggested: {len(improvements)} characters")
                    
                    # Step 3: Revise the draft
                    revision_prompt = prompting_service.get_revision_prompt(final_report, improvements)
                    
                    revised_report = await research_runtime.ask(
                        refinement_role,
                        name="Research Reviser",
                        instructions="You are an expert research writer revising drafts based on improvement plans.",
                        prompt=revision_prompt,
                        purpose="Revise the research report",
                        temperature=model_config.temperature,
                        max_tokens=model_config.max_tokens,
                    )
                    
                    # Quality check: Only use revision if it's substantive
                    if revised_report and len(revised_report) > len(final_report) * 0.8:
                        logger.info(f"✅ Revision accepted: {len(revised_report)} characters (was {len(final_report)})")
                        final_report = revised_report
                        results["final_report"] = revised_report
                        results[f"refinement_{iteration + 1}"] = {
                            "critique": critique,
                            "improvements": improvements,
                            "revised_length": len(revised_report)
                        }
                    else:
                        logger.warning("⚠️ Revision rejected (too short or empty)")
                
                logger.info(f"✅ Self-Refinement Complete: Final report length = {len(final_report)} characters")
                _guarantee_sources("final_report")
        
        # ============================================================
        # VALIDATION: Research Quality Assessment
        # ============================================================
        # Validate research quality for comprehensive/exhaustive modes
        if depth in ["comprehensive", "exhaustive"]:
            logger.info("🔍 Validating research quality")
            
            if execution_id in active_executions:
                active_executions[execution_id]["current_task"] = "Quality Validation"
                active_executions[execution_id]["progress"] = 91.0
            
            # Get the final report for validation
            final_report = results.get("final_report", results.get("draft_report", ""))
            
            if final_report:
                validator = get_validator()
                validation_result = await validator.validate_research_quality(
                    report=final_report,
                    depth=depth,
                    sources=report_sources,
                    metadata={
                        "research_aspects": depth_config.get("research_aspects", 0),
                        "max_sources": depth_config.get("max_sources", 0)
                    }
                )
                
                results["validation"] = {
                    "passed": validation_result.passed,
                    "score": validation_result.score,
                    "issues": validation_result.issues,
                    "warnings": validation_result.warnings,
                    "metrics": validation_result.metrics
                }
                
                logger.info("✅ Research validation completed", 
                           passed=validation_result.passed,
                           score=f"{validation_result.score:.2f}",
                           issues_count=len(validation_result.issues),
                           warnings_count=len(validation_result.warnings))
                
                # Log validation details
                if validation_result.issues:
                    logger.warning("⚠️ Validation issues", issues=validation_result.issues)
                if validation_result.warnings:
                    logger.info("📋 Validation warnings", warnings=validation_result.warnings)
                
                # ============================================================
                # MULTI-PASS REFINEMENT: Iterative Quality Improvement
                # ============================================================
                # Trigger refinement if validation fails (score < 0.75)
                if not validation_result.passed and validation_result.score < 0.75:
                    max_refinement_passes = 3 if depth == "comprehensive" else 5
                    refinement_pass = 0
                    
                    logger.info("🔄 Initiating multi-pass refinement", 
                               max_passes=max_refinement_passes,
                               current_score=f"{validation_result.score:.2f}")
                    
                    while refinement_pass < max_refinement_passes and not validation_result.passed:
                        refinement_pass += 1
                        
                        if execution_id in active_executions:
                            active_executions[execution_id]["current_task"] = f"Refinement Pass {refinement_pass}/{max_refinement_passes}"
                            active_executions[execution_id]["progress"] = 91.0 + (refinement_pass / max_refinement_passes) * 4.0
                        
                        logger.info(f"🔧 Refinement pass {refinement_pass}/{max_refinement_passes}")
                        
                        # Build refinement context from validation results
                        refinement_context = f"""
# Research Quality Issues Detected

## Validation Score: {validation_result.score:.2f}

## Critical Issues:
{chr(10).join(['- ' + issue for issue in validation_result.issues]) if validation_result.issues else 'None'}

## Warnings:
{chr(10).join(['- ' + warning for warning in validation_result.warnings]) if validation_result.warnings else 'None'}

## Quality Metrics:
{chr(10).join([f'- {k}: {v}' for k, v in validation_result.metrics.items()])}

## Current Report:
{final_report}

## Available Sources ({len(report_sources)}):
{chr(10).join([f"- [{s.get('title', 'Untitled')}]({s.get('url', 'No URL')}) - {s.get('source_type', 'Unknown type')}" for s in report_sources[:10]])}
{'... and ' + str(len(report_sources) - 10) + ' more sources' if len(report_sources) > 10 else ''}

## Instructions:
Please refine the research report to address the above issues. Focus on:
1. Meeting word count targets ({depth_config['report_min_words']}-{depth_config['report_max_words']} words)
2. Including more high-quality citations from available sources
3. Improving structural depth with required sections
4. Enhancing analysis depth with critical thinking
5. Leveraging source quality (prioritize peer-reviewed, government, and news sources)

Provide an improved version that maintains accuracy while addressing validation gaps.
"""
                        
                        # Create refinement agent (enhance reviewer capabilities)
                        try:
                            refinement_result = await orchestrator_instance.execute_agent(
                                agent_name="reviewer",
                                input_message=refinement_context,
                                execution_id=execution_id
                            )
                            
                            refined_report = refinement_result.get("output", "")
                            
                            if refined_report and len(refined_report) > len(final_report) * 0.8:
                                # Update final report with refined version
                                final_report = refined_report
                                results["final_report"] = refined_report
                                
                                # Re-validate the refined report
                                validation_result = await validator.validate_research_quality(
                                    report=refined_report,
                                    depth=depth,
                                    sources=report_sources,
                                    metadata={
                                        "research_aspects": depth_config.get("research_aspects", 0),
                                        "max_sources": depth_config.get("max_sources", 0),
                                        "refinement_pass": refinement_pass
                                    }
                                )
                                
                                logger.info(f"✨ Refinement pass {refinement_pass} completed",
                                           new_score=f"{validation_result.score:.2f}",
                                           passed=validation_result.passed)
                                
                                # Update validation results
                                results["validation"] = {
                                    "passed": validation_result.passed,
                                    "score": validation_result.score,
                                    "issues": validation_result.issues,
                                    "warnings": validation_result.warnings,
                                    "metrics": validation_result.metrics,
                                    "refinement_passes": refinement_pass
                                }
                                
                                # Break if validation passes or score improved significantly
                                if validation_result.passed:
                                    logger.info("🎯 Validation passed after refinement!")
                                    break
                                    
                            else:
                                logger.warning(f"⚠️ Refinement pass {refinement_pass} produced insufficient output, skipping")
                                break
                                
                        except Exception as e:
                            logger.error("Refinement pass failed", refinement_pass=refinement_pass, error_type=type(e).__name__)
                            break
                    
                    # Log final refinement status
                    if validation_result.passed:
                        logger.info("✅ Multi-pass refinement successful", 
                                   final_score=f"{validation_result.score:.2f}",
                                   passes_used=refinement_pass)
                    else:
                        logger.warning("⚠️ Refinement completed without passing validation",
                                      final_score=f"{validation_result.score:.2f}",
                                      passes_used=refinement_pass)
        
        # A refinement pass may have dropped the Sources section; rebuild it from the real sources if so.
        _guarantee_sources("final_report")

        # ============================================================
        # EXHAUSTIVE MODE: Multi-Perspective Analysis & Fact-Checking
        # ============================================================
        if depth == "exhaustive" and depth_config.get("enable_multi_perspective"):
            logger.info("🎭 EXHAUSTIVE MODE: Multi-perspective analysis")
            
            # Update progress
            if execution_id in active_executions:
                active_executions[execution_id]["current_task"] = "Multi-Perspective Analysis"
                active_executions[execution_id]["progress"] = 92.0
            
            # Get the final report for analysis
            final_report = results.get("final_report", results.get("draft_report", ""))
            
            if final_report:
                # Run multi-perspective analysis
                perspectives = await multi_perspective_analysis(
                    report=final_report,
                    runtime=research_runtime,
                    model=model_config.deployment_name
                )
                
                results["multi_perspective_analysis"] = perspectives
                logger.info("✅ Multi-perspective analysis completed", 
                           perspectives=list(perspectives.keys()))
        
        if depth == "exhaustive" and depth_config.get("enable_fact_checking"):
            logger.info("✓ EXHAUSTIVE MODE: Fact-checking layer")
            
            # Update progress
            if execution_id in active_executions:
                active_executions[execution_id]["current_task"] = "Fact-Checking"
                active_executions[execution_id]["progress"] = 95.0
            
            # Get the final report for fact-checking
            final_report = results.get("final_report", results.get("draft_report", ""))
            
            if final_report:
                # Run fact-checking (a model assessment of the report against the collected sources, see
                # ``advanced_research.fact_check_claims``; Tavily is only used when the web fallback is available)
                fact_check_results = await fact_check_claims(
                    report=final_report,
                    sources=report_sources,
                    runtime=research_runtime,
                    model=model_config.deployment_name,
                    tavily_search_service=tavily_service if web_available else None
                )
                
                results["fact_check"] = fact_check_results
                logger.info("✅ Fact-checking completed",
                           claims_analyzed=fact_check_results["sources_analyzed"])
        
        # Source Quality Assessment (for all modes)
        logger.info("📊 Assessing source quality")
        source_assessments = [assess_source_quality(s) for s in unique_sources]
        source_quality_summary = {
            "tier_1_count": len([a for a in source_assessments if a.tier.value == "peer_reviewed"]),
            "tier_2_count": len([a for a in source_assessments if a.tier.value == "primary_source"]),
            "tier_3_count": len([a for a in source_assessments if a.tier.value == "reputable_media"]),
            "tier_4_count": len([a for a in source_assessments if a.tier.value == "general_web"]),
            "average_quality_score": sum(a.score for a in source_assessments) / len(source_assessments) if source_assessments else 0
        }
        results["source_quality"] = source_quality_summary
        logger.info("Source quality distribution", **source_quality_summary)
        
        # Final progress update
        if execution_id in active_executions:
            active_executions[execution_id]["current_task"] = None
            active_executions[execution_id]["progress"] = 100.0
            
            # Update completed tasks based on what was actually run
            completed_tasks = [
                "Phase 1: Research Planning (sequential)",
                f"Phase 2: Multi-Query Deep Research ({len(unique_sources)} unique sources)",
                "Phase 3-6: Synthesis, Validation, Finalization, Summarization (sequential)"
            ]
            
            if "refinement_iterations" in results:
                completed_tasks.append(f"Multi-pass Refinement ({results['total_iterations']-1} iterations)")
            if "multi_perspective_analysis" in results:
                completed_tasks.append("Multi-Perspective Analysis (Technical/Business/Critical)")
            if "fact_check" in results:
                completed_tasks.append("Fact-Checking Layer")
            
            active_executions[execution_id]["completed_tasks"] = completed_tasks
        
        # Store sources in results for API response (plain dicts: JSON-safe, source-linked; web + uploaded documents)
        results["sources"] = [
            {
                "title": source["title"],
                "url": source["url"],
                "source_type": source["source_type"],
                "content": source["content"]
            }
            for source in report_sources
        ]
        results["sources_count"] = len(report_sources)
        
        logger.info("Code-based execution completed successfully using framework patterns", 
                   total_sources=len(report_sources))
        return results
        
    except Exception as e:
        logger.error("Code-based execution failed", error_type=type(e).__name__)
        raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle management for the application.

    Everything is keyless: model traffic goes through the APIM AI gateway and Cosmos DB, Blob Storage and
    Document Intelligence use the shared Entra credential. A service that is not configured disables that
    feature with an explicit error; nothing is substituted for it.
    """
    global agent_registry, orchestrator, research_runtime, tavily_service, repository
    global file_handler, doc_intelligence, doc_research_service
    
    # Startup
    logger.info("Starting Deep Research Backend API")
    
    # Shared telemetry initialiser (idempotent). A sensitive-data guard error aborts start-up on purpose.
    init_observability(app)

    settings = Settings()
    shared_credential = None

    # State: keyless Cosmos through the shared store (containers are provisioned by infrastructure, never here)
    if settings.cosmos_endpoint:
        repository = ResearchRepository(
            endpoint=settings.cosmos_endpoint,
            state_database=settings.state_database,
            state_container=settings.state_container,
            legacy_database=settings.legacy_database if settings.legacy_cosmos_configured else None,
            legacy_container=settings.legacy_container if settings.legacy_cosmos_configured else None,
            client_id=settings.azure_client_id,
        )
        try:
            await repository.initialize()
        except Exception as e:
            # The repository retries lazily on first use; until then persistence-backed routes answer 503.
            logger.warning("Research state is not reachable at start-up", error_type=type(e).__name__)
    else:
        repository = None
        logger.warning("COSMOSDB_ENDPOINT is not configured; research history and documents are unavailable")
    app.state.research_repository = repository

    # Models: GA agents over the shared factory (keyless Entra -> APIM AI gateway)
    try:
        research_runtime = ResearchRuntime.from_settings(settings)
        logger.info("Research runtime initialized", via_apim=research_runtime.via_apim)
    except Exception as e:
        research_runtime = None
        logger.error("Research runtime is not available", error_type=type(e).__name__)

    # Agents and orchestration: one engine (GA builders); there is no declarative YAML engine
    agent_registry = AgentRegistry(settings)
    orchestrator = ResearchOrchestrator(settings, agent_registry=agent_registry)
    if research_runtime is not None:
        await setup_research_agents(agent_registry, research_runtime)
    
    # Web search: optional and explicit. When it is not enabled research runs on the uploaded documents.
    tavily_service = TavilySearchService(api_key=settings.tavily_api_key)
    logger.info("Web search fallback status", enabled=tavily_service.available)
    
    # File handling services (keyless Blob Storage + managed Document Intelligence)
    handler: Optional[FileHandler] = None
    try:
        if settings.azure_blob_storage_name or settings.azure_document_intelligence_endpoint:
            shared_credential = build_async_credential(client_id=settings.azure_client_id)
        handler = FileHandler(
            repository=repository,
            azure_blob_storage_name=settings.azure_blob_storage_name,
            azure_storage_container=settings.azure_storage_container,
            azure_client_id=settings.azure_client_id,
            credential=shared_credential,
        )
        logger.info("File handler initialized")
        
        intelligence: Optional[DocumentIntelligenceService] = None
        if settings.azure_document_intelligence_endpoint:
            intelligence = DocumentIntelligenceService(
                endpoint=settings.azure_document_intelligence_endpoint,
                azure_client_id=settings.azure_client_id,
                credential=shared_credential,
            )
            logger.info("Document Intelligence service initialized")
        else:
            logger.warning("AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT is not configured; uploads cannot be processed")
        
        file_handler, doc_intelligence = handler, intelligence
        
        # Initialize Document Research service
        doc_research_service = DocumentResearchService(
            file_handler=file_handler,
            tavily_service=tavily_service
        )
        logger.info("Document research service initialized")
        
        # Wire up file router dependencies
        files_router.set_services(file_handler, doc_intelligence)
        app.state.file_handler = file_handler
        
    except Exception as e:
        if handler is not None and file_handler is None:
            await handler.shutdown()
        logger.warning(
            "Failed to initialize file handling services; file upload features will not be available",
            error_type=type(e).__name__,
        )
    
    logger.info("Deep Research Backend API started successfully")
    
    yield
    
    # Shutdown (each step is independent so one failure cannot leak the others)
    logger.info("Shutting down Deep Research Backend API")

    async def _close(step: str, closer: Any) -> None:
        try:
            await closer()
        except Exception as close_error:
            logger.warning("Shutdown step failed", step=step, error_type=type(close_error).__name__)

    if file_handler is not None:
        await _close("file_handler", file_handler.shutdown)
    if doc_intelligence is not None:
        await _close("document_intelligence", doc_intelligence.close)
    if shared_credential is not None:
        await _close("credential", shared_credential.close)
    if research_runtime is not None:
        await _close("research_runtime", research_runtime.close)
    if repository is not None:
        await _close("repository", repository.close)
    if agent_registry is not None:
        await _close("agent_registry", agent_registry.shutdown)

    # Leave no state behind for the next application start in this process
    files_router.set_services(None, None)
    app.state.research_repository = None
    app.state.file_handler = None
    agent_registry = orchestrator = research_runtime = tavily_service = repository = None
    file_handler = doc_intelligence = doc_research_service = None


# Create FastAPI app
app = FastAPI(
    title="Deep Research API",
    description="Backend API for the Deep Research application on the GA Microsoft Agent Framework",
    version="2.0.0",
    lifespan=lifespan
)

# Configure CORS
cors_origins_env = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173")
cors_origins = [origin.strip() for origin in cors_origins_env.split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
app.include_router(sessions.router)
app.include_router(files_router.router)


# Request/Response Models
class ResearchRequest(BaseModel):
    """Request to start a research workflow."""
    topic: str = Field(..., min_length=1, max_length=10000, description="The research topic or question")
    depth: str = Field(default="comprehensive", description="Research depth: quick, standard, comprehensive, exhaustive")
    max_sources: int = Field(default=10, description="Maximum number of sources to analyze")
    include_citations: bool = Field(default=True, description="Include citations in the report")
    execution_mode: str = Field(
        default="workflow", 
        description=(
            "Execution mode: workflow or maf-workflow (the GA graph-based workflow: planner, parallel researchers, "
            "synthesizer, reviewer, summarizer) or code (programmatic Sequential -> Concurrent -> Sequential patterns)"
        )
    )
    session_id: Optional[str] = Field(default=None, description="Optional session ID to use existing session")
    model_deployment: Optional[str] = Field(default=None, description="Optional: Override automatic model selection with specific deployment name")
    document_ids: List[str] = Field(
        default_factory=list,
        description="List of document IDs to include in research context"
    )


class ResearchResponse(BaseModel):
    """Response for research workflow initiation."""
    execution_id: str
    status: str
    message: str
    execution_mode: str
    orchestration_pattern: str


class ExecutionStatusResponse(BaseModel):
    """Execution status response."""
    execution_id: str
    status: str
    progress: float
    current_task: Optional[str] = None
    completed_tasks: List[str] = []
    failed_tasks: List[str] = []
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    duration: Optional[float] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None  # Technical details


class WorkflowInfoResponse(BaseModel):
    """Workflow configuration information."""
    name: str
    version: str
    description: str
    variables: List[Dict[str, Any]]
    tasks: List[Dict[str, Any]]
    total_tasks: int
    max_parallel_tasks: int
    timeout: int
    orchestration_pattern: str
    execution_modes: List[str]


# API Endpoints

@app.get("/api")
async def root():
    """Root API endpoint - returns API information."""
    return {
        "service": "Deep Research API",
        "version": "2.0.0",
        "status": "running",
        "framework": "Microsoft Agent Framework (GA)"
    }


@app.get("/health")
async def health_check():
    """Health check endpoint.

    ``workflow_engine`` keeps its historical key (the dashboard reads it); it is ``ready`` once the model runtime
    and the research orchestrator exist. ``components`` adds content-free readiness labels only.
    """
    ready = research_runtime is not None and orchestrator is not None
    return {
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "workflow_engine": "ready" if ready else "initializing",
        "components": {
            "model_runtime": "ready" if research_runtime is not None else "unavailable",
            "persistence": "configured" if repository is not None else "unavailable",
            "web_search": "enabled" if tavily_service is not None and tavily_service.available else "disabled",
            "document_upload": "configured" if file_handler is not None and doc_intelligence is not None else "unavailable",
        },
    }


#: Research areas run in parallel by the graph workflow (``maf_workflow.execute_maf_workflow_research``).
_GRAPH_RESEARCH_AREAS = 3


def _graph_workflow_info() -> WorkflowInfoResponse:
    """Describe the one execution graph: planner -> parallel researchers -> synthesizer -> reviewer -> summarizer.

    ``timeout`` is ``0`` because the graph enforces no per-executor or per-run deadline of its own (the model
    clients apply their request timeouts); the UI hides a zero timeout instead of showing a guarantee that does
    not exist.
    """
    researchers = [f"researcher_{index}" for index in range(_GRAPH_RESEARCH_AREAS)]
    tasks: List[Dict[str, Any]] = [
        {
            "id": "planner",
            "name": "Create Research Plan",
            "type": "agent",
            "description": "Analyze the topic (and any uploaded documents) and split it into research areas",
            "agent": "planner",
            "depends_on": [],
            "timeout": 0,
            "parallel": False,
        },
    ]
    for index, researcher_id in enumerate(researchers):
        tasks.append({
            "id": researcher_id,
            "name": f"Research Area {index + 1}",
            "type": "agent",
            "description": (
                "Run several search queries for one planned area against the web fallback (when enabled) and "
                "the uploaded documents, and extract grounded, source-linked findings"
            ),
            "agent": "researcher",
            "depends_on": ["planner"],
            "timeout": 0,
            "parallel": True,
        })
    tasks.extend([
        {
            "id": "synthesizer",
            "name": "Synthesize Findings",
            "type": "agent",
            "description": "Merge the findings of all research areas into one cited report draft",
            "agent": "synthesizer",
            "depends_on": researchers,
            "timeout": 0,
            "parallel": False,
        },
        {
            "id": "reviewer",
            "name": "Review and Refine",
            "type": "agent",
            "description": "Check the draft against the gathered sources and improve structure and clarity",
            "agent": "reviewer",
            "depends_on": ["synthesizer"],
            "timeout": 0,
            "parallel": False,
        },
        {
            "id": "summarizer",
            "name": "Executive Summary",
            "type": "agent",
            "description": "Write the executive summary and assemble the final, source-linked output",
            "agent": "summarizer",
            "depends_on": ["reviewer"],
            "timeout": 0,
            "parallel": False,
        },
    ])
    variables: List[Dict[str, Any]] = [
        {
            "name": "research_topic",
            "type": "string",
            "default": None,
            "required": True,
            "description": "The main topic or question to research",
        },
        {
            "name": "research_depth",
            "type": "string",
            "default": "comprehensive",
            "required": False,
            "description": "Research depth level: quick, standard, comprehensive, exhaustive",
        },
        {
            "name": "max_sources",
            "type": "number",
            "default": 10,
            "required": False,
            "description": "Maximum number of sources to analyze",
        },
        {
            "name": "include_citations",
            "type": "boolean",
            "default": True,
            "required": False,
            "description": "Whether to include citations in the final report",
        },
        {
            "name": "document_ids",
            "type": "array",
            "default": [],
            "required": False,
            "description": "Uploaded documents to ground the research in (PDF, DOCX or text)",
        },
    ]
    return WorkflowInfoResponse(
        name="deep_research_workflow",
        version="2.0",
        description=(
            "Graph-based multi-agent research workflow on the GA Microsoft Agent Framework: planning, parallel "
            "multi-query investigation, synthesis, review and an executive summary, grounded in real search "
            "results and uploaded documents"
        ),
        variables=variables,
        tasks=tasks,
        total_tasks=len(tasks),
        max_parallel_tasks=_GRAPH_RESEARCH_AREAS,
        timeout=0,
        orchestration_pattern="Graph (Planner → parallel Researchers → Synthesizer → Reviewer → Summarizer)",
        execution_modes=["workflow", "code", "maf-workflow"],
    )


@app.get("/api/workflow/info", response_model=WorkflowInfoResponse)
async def get_workflow_info():
    """Get workflow configuration information (the GA graph; there is no second, declarative engine)."""
    if research_runtime is None or orchestrator is None:
        raise HTTPException(status_code=503, detail="Research services are not initialized")
    return _graph_workflow_info()


@app.get("/api/documents/available")
async def get_available_documents(
    user_id: Optional[str] = None,  # accepted for client compatibility; the authenticated user always wins
    principal=Depends(current_principal),
):
    """
    Get list of the caller's available processed documents for research.

    Returns:
        List of available documents with metadata
    """
    if not doc_research_service:
        raise HTTPException(
            status_code=503,
            detail="Document research service not initialized"
        )
    
    try:
        documents = await doc_research_service.get_available_documents(principal_user_id(principal))
        
        return {
            "success": True,
            "documents": documents,
            "count": len(documents)
        }
    except PersistenceUnavailableError:
        raise HTTPException(status_code=503, detail="Document storage is not configured")
    except Exception as e:
        logger.error("Failed to get available documents", error_type=type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to get available documents")


#: Execution modes accepted by ``/api/research/start``. ``workflow`` is the UI's historical default (it used to
#: select a declarative YAML engine); it now runs the same GA graph as ``maf-workflow``, so exactly one engine
#: executes it and there is no second, parallel execution path.
_EXECUTION_MODES = ("workflow", "maf-workflow", "code")


def _execution_profile(execution_mode: str) -> Dict[str, Any]:
    """Engine label, orchestration pattern and phase breakdown shown by the execution monitor for a mode."""
    if execution_mode == "code":
        return {
            "workflow_engine": "Programmatic Code-based",
            "orchestration_pattern": "Hybrid (Sequential → Concurrent → Sequential)",
            "agents_used": ["planner", "writer", "reviewer", "summarizer"],
            "parallel_tasks": 5,
            "total_phases": 6,
            "pattern_details": {
                "phase_1": "Sequential Planning",
                "phase_2": "Concurrent Investigation (5 parallel research tasks)",
                "phase_3": "Sequential Synthesis",
                "phase_4": "Sequential Validation",
                "phase_5": "Sequential Finalization",
                "phase_6": "Sequential Summarization",
            },
        }
    return {
        "workflow_engine": "MAF Graph-based Workflows",
        "orchestration_pattern": "Graph-based (Executors with Fan-out/Fan-in)",
        "agents_used": ["planner", "researcher", "synthesizer", "reviewer", "summarizer"],
        "parallel_tasks": _GRAPH_RESEARCH_AREAS,
        "total_phases": 5,
        "pattern_details": {
            "planner": "Create research plan",
            "researchers": f"Parallel research (fan-out to {_GRAPH_RESEARCH_AREAS} executors)",
            "synthesizer": "Combine findings (fan-in from researchers)",
            "reviewer": "Validate quality",
            "summarizer": "Create executive summary",
        },
    }


@app.post("/api/research/start", response_model=ResearchResponse)
async def start_research(
    request: ResearchRequest,
    background_tasks: BackgroundTasks,
    principal=Depends(current_principal),
):
    """Start a new research workflow execution for the authenticated caller."""
    if agent_registry is None or orchestrator is None:
        raise HTTPException(status_code=503, detail="Services not initialized")
    if research_runtime is None:
        raise HTTPException(status_code=503, detail="Research model access is not configured")
    
    try:
        user_id = principal_user_id(principal)

        if request.execution_mode not in _EXECUTION_MODES:
            raise HTTPException(
                status_code=400,
                detail="Unknown execution_mode (expected workflow, maf-workflow or code)",
            )
        if request.depth not in DEPTH_CONFIGS:
            # A mistyped depth used to fall back silently to "comprehensive" (graph) or fail mid-run (code pipeline)
            raise HTTPException(
                status_code=400,
                detail="Unknown depth (expected quick, standard, comprehensive or exhaustive)",
            )
        if not request.topic.strip():
            raise HTTPException(status_code=400, detail="A research topic is required")
        if request.session_id is not None and not is_valid_session_id(request.session_id):
            raise HTTPException(status_code=400, detail="Invalid session_id")
        if request.model_deployment:
            # A selection that is not one of the served model aliases must not be silently remapped to another model
            known_deployments = {entry["deployment_name"].lower() for entry in _deployment_catalog()}
            if request.model_deployment.strip().lower() not in known_deployments:
                raise HTTPException(
                    status_code=400,
                    detail="Unknown model_deployment (see /api/models/deployments for the available models)",
                )
        
        # Generate execution ID
        execution_id = str(uuid.uuid4())
        
        # Prepare document context if documents are selected. Selected documents that cannot be loaded (removed,
        # still processing, or not the caller's) fail the request instead of silently running without them.
        document_context_data = None
        selected_documents = list(dict.fromkeys(request.document_ids))
        if selected_documents:
            logger.info("Preparing document context", document_count=len(selected_documents))
            document_context_data = await prepare_document_context(selected_documents, user_id)
            loaded_documents = document_context_data["documents_loaded"] if document_context_data else 0
            if loaded_documents < len(selected_documents):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{len(selected_documents) - loaded_documents} of {len(selected_documents)} "
                        "selected documents are not available"
                    ),
                )
            logger.info(
                "Document context prepared for research",
                document_count=len(selected_documents),
                total_words=document_context_data["document_stats"].get("total_words", 0),
                total_pages=document_context_data["document_stats"].get("total_pages", 0),
                context_length=len(document_context_data["document_context"]),
            )
        else:
            logger.info("No documents selected - using web search only")
        
        # Persist the session and the run (in-memory only when persistence is unavailable)
        session_id = request.session_id
        run_id = None
        if repository is not None:
            try:
                session_id = session_id or new_session_id()
                session = await repository.ensure_session(session_id, user_id)
                assert_owner(session, principal, what="Session")
                await repository.touch_session(session_id)

                # Create research run in the session
                run = ResearchRun(
                    run_id=execution_id,  # Use execution_id as run_id
                    session_id=session_id,
                    user_id=user_id,
                    topic=request.topic,
                    depth=request.depth,
                    max_sources=request.max_sources,
                    include_citations=request.include_citations,
                    execution_mode=request.execution_mode,
                    status="pending"
                )
                await repository.create_run(run)
                run_id = run.run_id
                logger.info("Created research run", session_id=session_id, run_id=run_id)
            except HTTPException:
                raise
            except Exception as e:
                logger.error(
                    "Failed to persist the research run; continuing without persistence",
                    error_type=type(e).__name__,
                )
        else:
            logger.warning("Research persistence is not configured; this run will not be saved")

        profile = _execution_profile(request.execution_mode)
        
        # Store execution info with metadata
        active_executions[execution_id] = {
            "id": execution_id,
            "status": "running",
            "start_time": utc_now().isoformat(),
            "request": request.model_dump(),
            "progress": 0.0,
            "current_task": "Initializing...",
            "completed_tasks": [],
            "failed_tasks": [],
            "user_id": user_id,  # Owner: every status/stream/export read is checked against it
            "session_id": session_id,  # For Cosmos DB persistence
            "run_id": run_id,  # For Cosmos DB persistence
            "metadata": {
                "topic": request.topic,  # Research topic/objective
                "execution_mode": request.execution_mode,
                "orchestration_pattern": profile["orchestration_pattern"],
                "framework": "Microsoft Agent Framework (GA)",
                "workflow_engine": profile["workflow_engine"],
                "agent_count": len(profile["agents_used"]),
                "agents_used": profile["agents_used"],
                "parallel_tasks": profile["parallel_tasks"],
                "total_phases": profile["total_phases"],
                "pattern_details": profile["pattern_details"]
            }
        }
        
        # Execute based on mode
        if request.execution_mode == "code":
            # Code-based execution: Use programmatic approach with orchestrator
            logger.info("Starting code-based research execution", execution_id=execution_id)
            background_tasks.add_task(
                execute_code_based_research,
                execution_id,
                agent_registry,
                orchestrator,
                request.topic,
                request.depth,
                request.max_sources,
                request.include_citations,
                document_context_data,  # Pass document context
                request.model_deployment
            )
        else:
            # Graph-based execution (maf-workflow, and the historical "workflow" default): one GA workflow
            logger.info(
                "Starting graph-based research execution",
                execution_id=execution_id,
                mode=request.execution_mode,
            )
            
            # Get depth configuration
            depth_config = DEPTH_CONFIGS.get(request.depth, DEPTH_CONFIGS["comprehensive"])
            max_sources_for_depth = depth_config["max_sources"]
            
            background_tasks.add_task(
                execute_maf_workflow_research_task,
                execution_id,
                request.topic,
                max_sources_for_depth,  # Use depth-specific max_sources
                document_context_data,  # Pass document context
                request.model_deployment
            )
        
        logger.info(
            "Started research execution",
            execution_id=execution_id,
            topic_chars=len(request.topic),
            mode=request.execution_mode,
        )
        
        return ResearchResponse(
            execution_id=execution_id,
            status="running",
            message=f"Research execution started (mode: {request.execution_mode})",
            execution_mode=request.execution_mode,
            orchestration_pattern=profile["orchestration_pattern"]
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to start research execution", error_type=type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to start execution")


def _rehydrate_result(run: ResearchRun) -> Optional[Dict[str, Any]]:
    """Rebuild the ``result`` payload the UI renders from a persisted run (``None`` when nothing was stored)."""
    task_results = run.result_sections or run.task_results or {}
    metadata_source = run.metadata or {}

    logger.info(
        "Rehydrating historical execution",
        execution_id=run.run_id,
        task_result_keys=list(task_results.keys()) if isinstance(task_results, dict) else type(task_results).__name__,
        metadata_keys=list(metadata_source.keys()) if isinstance(metadata_source, dict) else type(metadata_source).__name__,
    )

    def pick_value(key: str) -> Any:
        if isinstance(task_results, dict) and task_results.get(key):
            return task_results.get(key)
        if isinstance(metadata_source, dict):
            return metadata_source.get(key)
        return None

    result = {
        "research_plan": pick_value("research_plan") or "",
        "core_concepts": pick_value("core_concepts") or "",
        "current_state": pick_value("current_state") or "",
        "applications": pick_value("applications") or "",
        "challenges": pick_value("challenges") or "",
        "future_trends": pick_value("future_trends") or "",
        "final_report": run.research_report
            or pick_value("final_report")
            or pick_value("report")
            or "",
        "executive_summary": run.summary
            or pick_value("executive_summary")
            or pick_value("summary")
            or "",
        "validation_results": pick_value("validation_results") or "",
    }

    # Remove empty entries to avoid frontend fallback rendering
    result = {k: v for k, v in result.items() if v}
    return result or None


@app.get("/api/research/status/{execution_id}", response_model=ExecutionStatusResponse)
async def get_execution_status(execution_id: str, principal=Depends(current_principal)):
    """Get the status of a research execution (graph or code-based) owned by the caller."""
    user_id = principal_user_id(principal)
    
    # Check if execution is active (in-memory); a foreign execution answers 404 exactly like a missing one
    exec_info = _owned_run_or_404(user_id, execution_id)
    if exec_info is not None:
        # Both background tasks keep the final payload under "results" (the graph task also under "result")
        return ExecutionStatusResponse(
            execution_id=execution_id,
            status=exec_info.get("status", "running"),
            progress=exec_info.get("progress", 0.0),
            current_task=exec_info.get("current_task"),
            completed_tasks=exec_info.get("completed_tasks", []),
            failed_tasks=exec_info.get("failed_tasks", []),
            start_time=exec_info.get("start_time"),
            end_time=exec_info.get("end_time"),
            duration=exec_info.get("duration"),
            result=exec_info.get("results") or exec_info.get("result"),
            error=exec_info.get("error"),
            metadata=exec_info.get("metadata", {})
        )
    else:
        # Historical execution - load from persistence (404 for a missing or foreign run)
        try:
            logger.info("Loading historical execution", execution_id=execution_id)
            run = await _persisted_run_or_404(user_id, execution_id)
            
            # Build execution status from stored run data
            status = run.status
            progress = run.progress
            current_task = run.current_task
            completed_tasks = run.completed_tasks if run.completed_tasks else []
            failed_tasks = run.failed_tasks if run.failed_tasks else []
            
            # Time information
            start_time = run.started_at.isoformat() if run.started_at else None
            end_time = run.completed_at.isoformat() if run.completed_at else None
            duration = run.execution_time
            
            # Build result from stored data
            result = _rehydrate_result(run) if status == "completed" else None
            
            # Get error if failed
            error = run.error_message
            
            # Metadata - include orchestration pattern and framework info
            metadata = run.metadata if run.metadata else {}
            
            # Add top-level technical details to metadata if available
            if run.orchestration_pattern:
                metadata["orchestration_pattern"] = run.orchestration_pattern
            if run.framework:
                metadata["framework"] = run.framework
            if run.workflow_engine:
                metadata["workflow_engine"] = run.workflow_engine
            
            logger.info("Loaded historical execution", execution_id=execution_id, status=status, progress=progress)
            
            return ExecutionStatusResponse(
                execution_id=execution_id,
                status=status,
                progress=progress,
                current_task=current_task,
                completed_tasks=completed_tasks,
                failed_tasks=failed_tasks,
                start_time=start_time,
                end_time=end_time,
                duration=duration,
                result=result,
                error=error,
                metadata=metadata
            )
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Error loading historical execution", execution_id=execution_id, error_type=type(e).__name__)
            raise HTTPException(status_code=500, detail="Error loading execution from history")



@app.get("/api/research/list")
async def list_executions(principal=Depends(current_principal)):
    """List the caller's research executions (active ones plus those started in the last 24 hours)."""
    user_id = principal_user_id(principal)
    
    executions = []
    
    # Get active executions (in-memory) for this user
    for exec_id, exec_info in list(active_executions.items()):
        if exec_info.get("user_id") != user_id:
            continue  # Skip executions from other users

        request_info = exec_info.get("request", {})
        executions.append({
            "execution_id": exec_id,
            "status": exec_info.get("status", "running"),
            "topic": request_info.get("topic", "Unknown"),
            "start_time": exec_info.get("start_time"),
            "end_time": exec_info.get("end_time"),
        })

    # Get recent executions from persistence (last 24 hours, at most 50) for this user
    if repository is not None:
        try:
            recent_runs = await repository.get_recent_runs(
                user_id, since=utc_now() - timedelta(hours=24), limit=50
            )
            for item in recent_runs:
                run_id = item.get("run_id")
                # Only add if not already in active executions
                if run_id and run_id not in active_executions:
                    executions.append({
                        "execution_id": run_id,
                        "status": item.get("status", "unknown"),
                        "topic": item.get("topic", "Unknown"),
                        "start_time": item.get("started_at"),
                        "end_time": item.get("completed_at"),
                    })
        except Exception as e:
            logger.warning("Failed to load recent executions from persistence", error_type=type(e).__name__)
    
    return {"executions": executions}


@app.get("/api/models/deployments")
async def get_deployments():
    """
    Get the chat models this deployment serves (the accelerator's model-role aliases behind the AI gateway).

    ``chat_models`` is what the UI lists; there is no Azure OpenAI account or management-plane lookup behind it,
    so no capacity/SKU values are reported.
    """
    if research_runtime is None:
        raise HTTPException(status_code=503, detail="Research model access is not configured")

    chat_models = _deployment_catalog()
    return {
        "total_deployments": len(chat_models),
        "chat_models": chat_models,
        "embedding_models": [],
        "other_models": [],
        "account_info": {
            "source": "accelerator model-role aliases",
            "via_apim": research_runtime.via_apim,
        },
    }


@app.get("/api/models/config")
async def get_model_configs():
    """
    Get model configurations for all research depth levels.
    Shows recommended models, temperature, max_tokens for each depth.
    """
    if research_runtime is None:
        raise HTTPException(status_code=503, detail="Research model access is not configured")

    chat_models = _deployment_catalog()

    # Create model config service with the served model aliases
    config_service = ModelConfigService(available_deployments=chat_models)

    # Get configurations for all depth levels
    all_configs = config_service.get_all_depth_configs()

    return {
        "depth_configs": all_configs,
        "available_chat_models": chat_models
    }


@app.get("/api/models/for-depth/{depth}")
async def get_models_for_depth(depth: str):
    """
    Get recommended models for a specific research depth.
    
    Args:
        depth: Research depth (quick, standard, comprehensive, exhaustive)
    """
    if depth not in ["quick", "standard", "comprehensive", "exhaustive"]:
        raise HTTPException(status_code=400, detail="Invalid depth")
    if research_runtime is None:
        raise HTTPException(status_code=503, detail="Research model access is not configured")
    
    # Create model config service with the served model aliases
    config_service = ModelConfigService(available_deployments=_deployment_catalog())

    # Get recommended models for this depth
    recommended_models = config_service.get_available_models_for_depth(depth)

    # Get optimal config
    model_config = config_service.get_model_config_for_depth(depth)

    # Get the depth config to extract preferred models
    depth_config = MODEL_CONFIGS_BY_DEPTH.get(depth, {})

    # Return config in the format expected by frontend
    return {
        "deployment_name": model_config.deployment_name,
        "model_name": model_config.model_name,
        "temperature": model_config.temperature,
        "max_tokens": model_config.max_tokens,
        "use_reasoning_model": model_config.use_reasoning_model,
        "preferred_models": depth_config.get("preferred_models", []),
        "depth": depth,
        "recommended_models": recommended_models
    }


# ============================================================
# EXPORT ENDPOINTS
# ============================================================

class ExportRequest(BaseModel):
    """Request model for export endpoint"""
    execution_id: str
    include_metadata: bool = True


_EXPORT_FORMATS = {
    "markdown": ("text/markdown", "md"),
    "pdf": ("application/pdf", "pdf"),
    "html": ("text/html", "html"),
}


def _export_title(topic: Optional[str]) -> str:
    """Single-line, bounded document title derived from the research topic."""
    title = " ".join((topic or "").split())
    if not title:
        return "Research Report"
    return title if len(title) <= 120 else title[:117].rstrip() + "..."


def _export_filename(title: str, extension: str) -> str:
    """Header-safe download name (ASCII letters, digits, ``_`` and ``-`` only; bounded length)."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", title).strip("_")[:80] or "Research_Report"
    return f"{stem}.{extension}"


@app.post("/api/export/{format}")
async def export_report(
    format: str,
    request: ExportRequest,
    principal=Depends(current_principal),
):
    """Export one of the caller's research reports in the specified format.
    
    Args:
        format: Export format (markdown, pdf, html)
        request: Export request with execution_id and include_metadata
        
    Returns:
        FileResponse with the exported file (the temporary file is removed once it has been sent)
    """
    if format not in _EXPORT_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid format. Must be one of: {', '.join(_EXPORT_FORMATS)}"
        )
    user_id = principal_user_id(principal)

    try:
        # Active executions are held in memory; everything else is looked up in persistence. Either way the
        # execution must belong to the caller (a foreign or missing one is a 404).
        info = _owned_run_or_404(user_id, request.execution_id)
        if info is not None:
            final_report = (info.get("results") or info.get("result") or {}).get("final_report")
            topic = (info.get("request") or {}).get("topic")
        else:
            run = await _persisted_run_or_404(user_id, request.execution_id)
            final_report = run.research_report
            topic = run.topic

        if not final_report:
            raise HTTPException(status_code=404, detail="No report content found for this execution")

        title = _export_title(topic)
        media_type, extension = _EXPORT_FORMATS[format]

        # A random export id keeps caller-supplied text out of the temporary file name and makes
        # concurrent exports of the same run independent of each other.
        export_id = uuid.uuid4().hex
        export_service = get_export_service()
        export_method = {
            "markdown": export_service.export_markdown,
            "pdf": export_service.export_pdf,
            "html": export_service.export_html,
        }[format]
        file_path = await export_method(
            report_content=final_report,
            title=title,
            export_id=export_id,
            include_metadata=request.include_metadata
        )

        logger.info("Export successful", format=format, export_id=export_id)

        # FileResponse sets Content-Disposition from ``filename``; the temporary file is deleted after it is sent
        return FileResponse(
            path=file_path,
            media_type=media_type,
            filename=_export_filename(title, extension),
            background=BackgroundTask(export_service.cleanup_export_file, file_path),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Export failed", format=format, error_type=type(e).__name__)
        raise HTTPException(status_code=500, detail="Export failed")


@app.websocket("/ws/research/{execution_id}")
async def websocket_research_updates(websocket: WebSocket, execution_id: str):
    """WebSocket endpoint for real-time research updates (authenticated; the caller's own executions only).

    The handshake is authenticated before it is accepted: a failure closes it with policy-violation code 1008.
    A browser cannot set an ``Authorization`` header on a WebSocket, so a browser client needs a token-forwarding
    gateway or a handshake-ticket scheme; polling ``/api/research/status/{id}`` does not need a socket at all.
    """
    try:
        principal = authenticate_request_headers(websocket.headers)
    except HTTPException:
        await websocket.close(code=1008)
        return
    user_id = principal_user_id(principal)

    await websocket.accept()
    subscribed = False
    
    try:
        logger.info("WebSocket connected", execution_id=execution_id)
        
        # The execution is either active in this process or persisted; either way it must belong to the caller,
        # and a foreign execution is reported exactly like a missing one.
        exec_info: Optional[Dict[str, Any]] = None
        run: Optional[ResearchRun] = None
        try:
            exec_info = _owned_run_or_404(user_id, execution_id)
            if exec_info is None:
                run = await _persisted_run_or_404(user_id, execution_id)
        except HTTPException as exc:
            await websocket.send_json({
                "type": "error",
                "execution_id": execution_id,
                "error": (
                    "Research history is temporarily unavailable"
                    if exc.status_code == 503
                    else "Execution not found in active executions or history"
                ),
            })
            await websocket.close()
            return

        if run is not None:
            # Historical execution - send its complete state once
            logger.info("Sending historical execution over WebSocket", execution_id=execution_id)
            await websocket.send_json({
                "type": "status",
                "execution_id": execution_id,
                "status": run.status,
                "message": "Loaded historical execution"
            })

            # Send task details from execution_details if available
            if run.execution_details and "tasks" in run.execution_details:
                for task in run.execution_details["tasks"]:
                    await websocket.send_json(sanitize_for_json({
                        "type": "task_update",
                        "execution_id": execution_id,
                        "task_id": task.get("task_number", 0),
                        "task_name": task.get("name", "Unknown"),
                        "status": task.get("status", "unknown"),
                        "agent": task.get("agent", ""),
                        "output": task.get("output", ""),
                        "duration": task.get("duration")
                    }))

            # Send final completion status
            await websocket.send_json(sanitize_for_json({
                "type": "completed",
                "execution_id": execution_id,
                "status": run.status,
                "result": _rehydrate_result(run),
                "error": run.error_message
            }))

            # Keep the connection open (nothing further is sent) until the client closes it
            while True:
                await websocket.receive_text()

        # Active execution: the sockets of this execution (all authenticated as its owner) also receive the
        # completion broadcast from the background task
        websocket_connections.setdefault(execution_id, []).append(websocket)
        subscribed = True

        await websocket.send_json({
            "type": "status",
            "execution_id": execution_id,
            "status": exec_info.get("status", "running"),
            "message": "Connected to execution updates"
        })

        # Keep connection alive and send updates until the execution reaches a terminal state
        while True:
            exec_info = active_executions.get(execution_id)
            if exec_info is None:
                await websocket.close()
                break

            status = exec_info.get("status", "running")
            progress = float(exec_info.get("progress") or 0.0)

            # Send progress update
            await websocket.send_json({
                "type": "progress",
                "execution_id": execution_id,
                "status": status,
                "progress": progress,
                "current_task": exec_info.get("current_task"),
                "message": f"Progress: {progress:.1f}%"
            })

            # Check if execution is complete
            if status in _TERMINAL_STATUSES:
                await websocket.send_json(sanitize_for_json({
                    "type": "completed",
                    "execution_id": execution_id,
                    "status": status,
                    "result": exec_info.get("results") or exec_info.get("result"),
                    "error": exec_info.get("error")
                }))
                await websocket.close()
                break
            
            await asyncio.sleep(1)
            
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected", execution_id=execution_id)
    except Exception as e:
        logger.error("WebSocket error", error_type=type(e).__name__)
    finally:
        if subscribed:
            _unsubscribe(execution_id, websocket)


async def save_execution_to_cosmos(execution_id: str, status: str, results: Dict[str, Any], execution_details: Optional[Dict[str, Any]] = None):
    """
    Persist the outcome of an execution on its research run (repository: Cosmos DB through the shared store).
    Works for both execution paths: the GA workflow graph (``workflow``/``maf-workflow``) and the code pipeline.
    A persistence failure is logged (error type only) and never fails the research run itself.
    """
    try:
        exec_info = active_executions.get(execution_id, {})
        run_id = exec_info.get("run_id")
        session_id = exec_info.get("session_id")

        logger.info("Saving execution", execution_id=execution_id, status=status)

        if not run_id or not session_id:
            logger.warning("Cannot save the execution: it has no persisted run (persistence is not configured)")
            return

        if repository is None:
            logger.warning("Cannot save the execution: research persistence is not configured")
            return

        # Prepare update data
        update_data = {
            "status": "completed" if status in ["success", "completed"] else "failed",
            "progress": 100.0 if status in ["success", "completed"] else exec_info.get("progress", 0),
            "completed_at": utc_now(),
        }
        
        # Add execution details if provided (from workflow mode)
        if execution_details:
            update_data["execution_details"] = sanitize_for_json(execution_details)
        
        # Extract and save results
        metadata_fields = [
            "research_plan",
            "core_concepts",
            "current_state",
            "applications",
            "challenges",
            "future_trends",
            "draft_report",
            "validation_results",
        ]

        if results:
            safe_results = sanitize_for_json(results)

            if isinstance(safe_results, dict):
                logger.info(
                    "Persisting research results",
                    execution_id=execution_id,
                    result_keys=list(safe_results.keys()),
                    has_nested_result="result" in safe_results,
                    has_metadata="metadata" in safe_results
                )

                def collect_candidate_dicts(root: Any) -> List[Dict[str, Any]]:
                    candidates: List[Dict[str, Any]] = []
                    seen: Set[int] = set()
                    stack: List[Any] = [root]
                    while stack:
                        current = stack.pop()
                        identity = id(current)
                        if identity in seen:
                            continue
                        seen.add(identity)
                        if isinstance(current, dict):
                            candidates.append(current)
                            for nested_value in current.values():
                                if isinstance(nested_value, (dict, list, tuple)):
                                    stack.append(nested_value)
                        elif isinstance(current, (list, tuple)):
                            for item in current:
                                if isinstance(item, (dict, list, tuple)):
                                    stack.append(item)
                    return candidates

                candidate_dicts = collect_candidate_dicts(safe_results)

                def extract_value(*aliases: str):
                    for candidate in candidate_dicts:
                        for alias in aliases:
                            if alias in candidate:
                                value = candidate[alias]
                                if value not in (None, "", [], {}):
                                    return value
                    return None

                section_aliases = {
                    "research_plan": ("research_plan", "plan"),
                    "core_concepts": ("core_concepts",),
                    "current_state": ("current_state",),
                    "applications": ("applications",),
                    "challenges": ("challenges",),
                    "future_trends": ("future_trends",),
                    "draft_report": ("draft_report", "draftReport"),
                    "final_report": ("final_report", "report", "finalReport"),
                    "executive_summary": ("executive_summary", "summary", "executiveSummary"),
                    "validation_results": ("validation_results", "validation", "validationResults"),
                    "citations": ("citations", "references"),
                    "sources": ("sources", "source_list"),
                    "sources_count": ("sources_count", "sources_analyzed", "sourcesAnalyzed", "total_sources"),
                    "source_quality": ("source_quality", "sourceQuality"),
                }

                extracted_sections: Dict[str, Any] = {}
                for canonical, aliases in section_aliases.items():
                    value = extract_value(*aliases)
                    if value not in (None, "", [], {}):
                        extracted_sections[canonical] = value

                logger.info(
                    "Extracted canonical sections from research results",
                    execution_id=execution_id,
                    section_keys=list(extracted_sections.keys())
                )

                final_report = extracted_sections.get("final_report") or safe_results.get("final_report") or safe_results.get("report")
                summary_text = extracted_sections.get("executive_summary") or safe_results.get("executive_summary") or safe_results.get("summary")
                research_plan_value = extracted_sections.get("research_plan") or safe_results.get("research_plan")
                citations_value = extracted_sections.get("citations") or safe_results.get("citations")
                sources_value = extracted_sections.get("sources") or safe_results.get("sources")
                validation_value = extracted_sections.get("validation_results") or safe_results.get("validation_results")
                sources_count_value = extracted_sections.get("sources_count") or extract_value("sources_analyzed", "sourcesAnalyzed", "total_sources")

                if final_report:
                    update_data["research_report"] = final_report

                if summary_text:
                    update_data["summary"] = summary_text

                if research_plan_value:
                    update_data["research_plan"] = research_plan_value

                if citations_value:
                    update_data["citations"] = citations_value

                if sources_count_value is not None:
                    try:
                        update_data["sources_analyzed"] = int(float(sources_count_value))
                    except (TypeError, ValueError):
                        pass
                elif safe_results.get("sources_analyzed") is not None:
                    update_data["sources_analyzed"] = safe_results.get("sources_analyzed")

                task_results_payload = dict(safe_results)
                for key, value in extracted_sections.items():
                    task_results_payload.setdefault(key, value)
                update_data["task_results"] = task_results_payload

                if extracted_sections:
                    update_data["result_sections"] = extracted_sections

                # Merge selected result fields into metadata while preserving original metadata
                existing_metadata = sanitize_for_json(exec_info.get("metadata", {}))
                metadata_update = dict(existing_metadata) if isinstance(existing_metadata, dict) else {}

                for key in metadata_fields:
                    value = extracted_sections.get(key) or safe_results.get(key)
                    if value:
                        metadata_update[key] = value

                if summary_text:
                    metadata_update["executive_summary"] = summary_text
                if final_report:
                    metadata_update["final_report"] = final_report
                if citations_value:
                    metadata_update["citations"] = citations_value
                if sources_value and isinstance(sources_value, (list, dict, str)):
                    metadata_update["sources"] = sources_value
                if validation_value:
                    metadata_update["validation_results"] = validation_value
                if extracted_sections.get("source_quality"):
                    metadata_update["source_quality"] = extracted_sections["source_quality"]
                if extracted_sections:
                    metadata_update["result_sections"] = extracted_sections
                if task_results_payload:
                    metadata_update["raw_results"] = task_results_payload

                update_data["metadata"] = metadata_update

                # Also save orchestration pattern and framework info at top level (if present)
                if metadata_update:
                    pattern = metadata_update.get("orchestration_pattern")
                    framework = metadata_update.get("framework")
                    engine = metadata_update.get("workflow_engine")

                    if pattern:
                        update_data["orchestration_pattern"] = pattern
                    if framework:
                        update_data["framework"] = framework
                    if engine:
                        update_data["workflow_engine"] = engine
            else:
                update_data["task_results"] = safe_results
        
        # Add completed tasks from exec_info
        if "completed_tasks" in exec_info:
            update_data["completed_tasks"] = sanitize_for_json(exec_info["completed_tasks"])

        # A failed run keeps its (content-free) failure text so a reload of the history shows why it failed
        if update_data["status"] == "failed" and exec_info.get("error"):
            update_data["error_message"] = str(exec_info["error"])[:500]
        
        await repository.update_run(run_id, update_data)
        logger.info("Saved execution", execution_id=execution_id, status=update_data["status"])
        
    except Exception as e:
        logger.error("Failed to save the execution", execution_id=execution_id, error_type=type(e).__name__)


def _elapsed_seconds(started_iso: Optional[str]) -> Optional[float]:
    """Seconds since an ISO-8601 start time (``None`` when it cannot be read)."""
    if not started_iso:
        return None
    try:
        started = datetime.fromisoformat(started_iso)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return max(0.0, (utc_now() - started).total_seconds())


def _task_rows(completed_tasks: List[str]) -> List[Dict[str, Any]]:
    """``execution_details`` task rows for the executors that completed (the UI's task list)."""
    return [
        {
            "task_number": index,
            "name": executor_id,
            "status": "completed",
            "agent": executor_id,
            "output": "",  # the graph does not keep per-executor output
            "duration": None,
        }
        for index, executor_id in enumerate(completed_tasks, 1)
    ]


async def _record_failed_execution(execution_id: str, error_text: str, execution_mode: str) -> None:
    """Mark an execution failed, persist it and tell its sockets (content-free ``error_text`` only)."""
    exec_info = active_executions.get(execution_id)
    if exec_info is None:
        return

    exec_info["status"] = "failed"
    exec_info["end_time"] = utc_now().isoformat()
    exec_info["current_task"] = "Failed"
    exec_info["error"] = error_text
    duration = _elapsed_seconds(exec_info.get("start_time"))
    if duration is not None:
        exec_info["duration"] = duration

    completed_tasks = list(exec_info.get("completed_tasks", []))
    execution_details = {
        "tasks": _task_rows(completed_tasks)
        + [
            {
                "task_number": len(completed_tasks) + 1,
                "name": "workflow",
                "status": "failed",
                "agent": execution_mode,
                "output": error_text,
            }
        ],
        "execution_mode": execution_mode,
        "error": error_text,
    }

    await save_execution_to_cosmos(
        execution_id=execution_id,
        status="failed",
        results={"error": error_text},
        execution_details=execution_details,
    )
    await broadcast_to_execution(
        execution_id,
        {"type": "error", "execution_id": execution_id, "status": "failed", "error": error_text},
    )


async def execute_maf_workflow_research_task(
    execution_id: str,
    topic: str,
    max_sources: int,
    document_context_data: Optional[Dict[str, Any]] = None,
    model_deployment: Optional[str] = None
):
    """Background task to execute the GA graph-based research workflow (planner, researchers, synthesizer, reviewer, summarizer)."""
    execution_mode = (active_executions.get(execution_id, {}).get("metadata") or {}).get("execution_mode", "maf-workflow")
    try:
        logger.info("Starting MAF workflow research execution", execution_id=execution_id, topic_chars=len(topic or ""))

        if research_runtime is None:
            raise ResearchConfigError("Research model access is not configured")
        
        # Extract document context if available
        document_context = ""
        document_sources = []
        
        if document_context_data:
            document_context = document_context_data.get("document_context", "")
            document_sources = document_context_data.get("document_sources", [])
            logger.info(
                "MAF workflow will include document context",
                doc_words=document_context_data.get("document_stats", {}).get("total_words", 0),
                doc_pages=document_context_data.get("document_stats", {}).get("total_pages", 0)
            )
        
        # Update initial progress
        if execution_id in active_executions:
            active_executions[execution_id]["progress"] = 0.0
            active_executions[execution_id]["current_task"] = "Initializing MAF workflow..."
        
        # Update progress
        if execution_id in active_executions:
            active_executions[execution_id]["progress"] = 10.0
            active_executions[execution_id]["current_task"] = "Creating workflow graph..."
        
        # Execute MAF workflow with progress callback
        completed_executors = set()
        total_executors = 7  # planner + 3 researchers + synthesizer + reviewer + summarizer
        
        async def progress_callback(event_type: str, executor_id: str = None):
            """Update progress based on workflow events."""
            if execution_id not in active_executions:
                return
            
            if event_type == "executor_completed" and executor_id:
                completed_executors.add(executor_id)
                progress = 10 + (len(completed_executors) / total_executors) * 80  # 10-90%
                active_executions[execution_id]["progress"] = progress
                active_executions[execution_id]["current_task"] = f"Completed: {executor_id}"
                active_executions[execution_id]["completed_tasks"].append(executor_id)
                await broadcast_to_execution(
                    execution_id,
                    {
                        "type": "progress",
                        "execution_id": execution_id,
                        "status": "running",
                        "progress": progress,
                        "current_task": f"Completed: {executor_id}",
                        "message": f"Progress: {progress:.1f}%",
                    },
                )
        
        # Execute MAF workflow with multi-query configuration
        results = await maf_workflow.execute_maf_workflow_research(
            topic=topic,
            execution_id=execution_id,
            runtime=research_runtime,
            tavily_service=tavily_service,
            model=model_deployment,
            max_sources=max_sources,
            queries_per_area=2,  # Multi-query deep research
            results_per_query=5,
            progress_callback=progress_callback,
            document_context=document_context,
            document_sources=document_sources
        )
        
        succeeded = results.get("status") == "completed"
        safe_results = sanitize_for_json(results)

        # Update execution status with results
        if execution_id in active_executions:
            exec_info = active_executions[execution_id]
            exec_info["result"] = safe_results
            exec_info["results"] = safe_results

            if not succeeded:
                # A failed or empty run is reported as failed with its (content-free) reason - never as a
                # completed run with an empty report.
                error_text = str(results.get("error") or "The research workflow produced no report")
                logger.error("MAF workflow research did not complete", execution_id=execution_id, status=results.get("status"))
                await _record_failed_execution(execution_id, error_text, execution_mode)
                return

            exec_info["status"] = "completed"
            exec_info["progress"] = 100.0
            exec_info["current_task"] = "Completed"
            exec_info["end_time"] = utc_now().isoformat()
            
            duration = _elapsed_seconds(exec_info.get("start_time"))
            exec_info["duration"] = duration
            
            # Build execution_details from completed_tasks
            completed_tasks = exec_info.get("completed_tasks", [])
            
            execution_details = {
                "tasks": _task_rows(list(completed_tasks)),
                "total_duration": duration,
                "execution_mode": execution_mode
            }
            
            # Save to Cosmos DB with execution details
            await save_execution_to_cosmos(
                execution_id=execution_id,
                status="completed",
                results=safe_results,
                execution_details=execution_details
            )
            
            # Broadcast completion to this execution's WebSocket clients
            await broadcast_to_execution(
                execution_id,
                {
                    "type": "complete",
                    "execution_id": execution_id,
                    "status": "completed",
                    "results": safe_results
                },
            )
        
        logger.info("MAF workflow research completed", execution_id=execution_id, status=results.get("status"))
        
    except Exception as e:
        logger.error("Error in MAF workflow research execution", execution_id=execution_id, error_type=type(e).__name__)
        await _record_failed_execution(execution_id, _safe_error_text(e), execution_mode)


async def execute_code_based_research(
    execution_id: str,
    registry: AgentRegistry,
    orchestrator_instance: ResearchOrchestrator,
    topic: str,
    depth: str,
    max_sources: int,
    include_citations: bool,
    document_context_data: Optional[Dict[str, Any]] = None,
    model_deployment: Optional[str] = None
):
    """Background task to execute code-based (programmatic) research with orchestrator."""
    try:
        logger.info("Starting code-based research execution with orchestrator", execution_id=execution_id, topic_chars=len(topic or ""))
        
        # Call the programmatic execution function with orchestrator
        results = await execute_research_programmatically(
            agent_registry=registry,
            orchestrator_instance=orchestrator_instance,
            execution_id=execution_id,
            topic=topic,
            depth=depth,
            max_sources=max_sources,
            include_citations=include_citations,
            document_context_data=document_context_data,
            model_deployment=model_deployment
        )
        safe_results = sanitize_for_json(results)
        
        # Update execution status with results
        if execution_id in active_executions:
            exec_info = active_executions[execution_id]
            exec_info["status"] = "success"  # the UI and the persistence step accept 'success' and 'completed'
            exec_info["end_time"] = utc_now().isoformat()
            exec_info["result"] = safe_results
            exec_info["results"] = safe_results
            
            duration = _elapsed_seconds(exec_info.get("start_time"))
            exec_info["duration"] = duration
            
            # Build execution_details from completed_tasks and results
            completed_tasks = exec_info.get("completed_tasks", [])
            
            # Create execution details with task breakdown
            execution_details = {
                "tasks": [],
                "total_duration": duration,
                "execution_mode": "code"
            }
            
            # Map completed tasks to execution details with actual research outputs
            # Build comprehensive output for Phase 2 (5 concurrent research tasks)
            phase2_outputs = []
            if results.get("core_concepts"):
                phase2_outputs.append(f"**Core Concepts:**\n{results['core_concepts']}")
            if results.get("current_state"):
                phase2_outputs.append(f"**Current State:**\n{results['current_state']}")
            if results.get("applications"):
                phase2_outputs.append(f"**Applications:**\n{results['applications']}")
            if results.get("challenges"):
                phase2_outputs.append(f"**Challenges:**\n{results['challenges']}")
            if results.get("future_trends"):
                phase2_outputs.append(f"**Future Trends:**\n{results['future_trends']}")
            
            phase2_combined_output = "\n\n".join(phase2_outputs) if phase2_outputs else "Completed 5 concurrent research tasks"
            
            # Build comprehensive output for Phase 3-6 (synthesis results)
            phase3_outputs = []
            if results.get("draft_report"):
                phase3_outputs.append(f"**Draft Report (Writer):**\n{results['draft_report']}")
            if results.get("validation_results"):
                phase3_outputs.append(f"**Validation Results (Reviewer):**\n{results['validation_results']}")
            if results.get("executive_summary"):
                phase3_outputs.append(f"**Executive Summary (Summarizer):**\n{results['executive_summary']}")
            
            phase3_combined_output = "\n\n".join(phase3_outputs) if phase3_outputs else results.get("final_report", "")
            
            # The completed task names carry run-specific counts ("... (12 unique sources)"), so they are
            # matched by their phase prefix.
            task_mapping = {
                "Phase 1": {
                    "agent": "planner",
                    "output": results.get("research_plan", "")
                },
                "Phase 2": {
                    "agent": "researcher (concurrent)",
                    "output": phase2_combined_output
                },
                "Phase 3-6": {
                    "agent": "writer → reviewer → summarizer",
                    "output": phase3_combined_output
                }
            }
            
            for i, task_name in enumerate(completed_tasks, 1):
                task_info = next(
                    (info for prefix, info in task_mapping.items() if str(task_name).startswith(prefix)),
                    {},
                )
                execution_details["tasks"].append({
                    "task_number": i,
                    "name": task_name,
                    "status": "completed",
                    "agent": task_info.get("agent", "code-based"),
                    "output": task_info.get("output", ""),
                    "duration": None  # Code mode doesn't track per-task duration
                })
            
            # Save to Cosmos DB with execution details
            await save_execution_to_cosmos(
                execution_id=execution_id,
                status="success",
                results=safe_results,
                execution_details=execution_details
            )
            
            # Broadcast completion to this execution's WebSocket clients
            await broadcast_to_execution(
                execution_id,
                {
                    "type": "complete",
                    "execution_id": execution_id,
                    "status": "success",
                    "results": safe_results
                },
            )
        
        logger.info("Code-based research completed successfully", execution_id=execution_id)
        
    except Exception as e:
        logger.error("Error in code-based research execution", execution_id=execution_id, error_type=type(e).__name__)
        await _record_failed_execution(execution_id, _safe_error_text(e), "code")


# Mount static files (frontend build) if they exist
# This allows serving the frontend from the same container
# __file__ is /app/app/main.py, so parent.parent gives us /app
static_dir = Path(__file__).parent.parent / "static"
if static_dir.exists() and static_dir.is_dir():
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse
    
    # Serve static files
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")
    
    # Serve index.html for all other routes (SPA support)
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the React SPA for all non-API routes."""
        # Don't interfere with API routes and specific endpoints
        if (full_path.startswith("api/") or 
            full_path.startswith("ws/") or 
            full_path == "health" or
            full_path == "docs" or
            full_path == "redoc" or
            full_path == "openapi.json"):
            raise HTTPException(status_code=404)
        
        # If it's the root path or any other path, serve index.html
        index_file = static_dir / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        else:
            raise HTTPException(status_code=404)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
