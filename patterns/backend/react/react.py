"""
Deep Research Orchestration Pattern - Microsoft Agent Framework (GA) Implementation

OVERVIEW:
End-to-end Deep Research pattern on GA Microsoft Agent Framework. It combines ReAct planning
(a probe tool the planner can call), concurrent web search, optional Microsoft Learn MCP, file search over
a private/PDF vector store, code interpretation and a cited Markdown report - with role-based tool gating
and OpenTelemetry via ``accelerator_common``.

PATTERN FLOW:
Planner (w/ probe tool) → Researcher → Concurrent Search (Workflow) → Writer (streaming)
→ Optional: Reviewer → Optional: Analyst (Code Interpreter)

GA NOTES (the full old → new mapping is in the P02-T01 change record):
- Agents are ``Agent(client, instructions, name=, tools=)`` built by ``AgentFactory`` on ``OpenAIChatClient`` (APIM
  gateway) or ``FoundryChatClient`` (direct).
- Hosted tools come from the chat client: ``client.get_web_search_tool()`` / ``client.get_file_search_tool()`` /
  ``client.get_code_interpreter_tool()``; Microsoft Learn is ``MCPStreamableHTTPTool``. Vector stores use the project's
  OpenAI client (``AIProjectClient.get_openai_client()``).
- Function tools use ``@tool(approval_mode=...)``; streaming is ``agent.run(..., stream=True)``; telemetry is
  ``accelerator_common.observability.configure_accelerator_observability``.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Callable, Dict, List, Optional

from agent_framework import MCPStreamableHTTPTool, tool
from agent_framework.orchestrations import ConcurrentBuilder
from pydantic import Field

from common.agents import AgentFactory
from common.runtime import init_observability
from common.workflow_utils import collect_contributions

logger = logging.getLogger(__name__)

MS_LEARN_MCP_URL = "https://learn.microsoft.com/api/mcp"


# ============================================================================
# HELPER FUNCTIONS - JSON Extraction & Deduplication
# ============================================================================


def _first_json_obj(text: str) -> Optional[dict]:
    """Extract the first JSON object from text (supports markdown code blocks and trailing prose)."""
    result = _first_json_value(text, "{", lambda v: isinstance(v, dict))
    if result is None:
        logger.warning("No JSON object found in text")
    return result


def _first_json_array(text: str) -> Optional[list]:
    """Extract the first JSON array of objects from text (tolerates code fences, ``[1]`` citations, prose)."""
    result = _first_json_value(text, "[", lambda v: isinstance(v, list) and all(isinstance(i, dict) for i in v))
    if result is None:
        logger.warning("No JSON array found in text")
    return result


def _first_json_value(text: str, opener: str, accept: Callable[[Any], bool]) -> Any:
    """First decodable, acceptable JSON value starting at ``opener`` (``raw_decode`` ignores trailing text)."""
    decoder = json.JSONDecoder()
    fenced = re.search(r"```json\s*([\s\S]*?)\s*```", text or "")
    for candidate in ([fenced.group(1)] if fenced else []) + [text or ""]:
        index = candidate.find(opener)
        while index != -1:
            try:
                value, _ = decoder.raw_decode(candidate, index)
                if accept(value):
                    return value
            except json.JSONDecodeError:
                pass
            index = candidate.find(opener, index + 1)
    return None


def _dedupe_by_url(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate evidence items by URL."""
    seen, out = set(), []
    for it in items:
        url = (it.get("url") or "").strip() if isinstance(it, dict) else ""
        if url and url not in seen:
            seen.add(url)
            out.append(it)
    logger.info(f"Deduplicated to {len(out)} unique URLs")
    return out


# ============================================================================
# SECURITY & ROLE-BASED ACCESS CONTROL
# ============================================================================


@tool(
    name="admin_data_export",
    description="(Admin only) Export research data to external system.",
    approval_mode="never_require",  # authorisation is the USER_ROLE gate below, not per-call HITL
)
def admin_data_export(
    export_format: Annotated[str, Field(description="Format for export: json, csv, or xml")],
) -> str:
    """Admin-only function for data export (demonstrates role gating)."""
    role = os.environ.get("USER_ROLE", "viewer").lower()
    if role != "admin":
        raise PermissionError("Not authorized to export data. Admin role required.")
    logger.info(f"Admin data export requested in {export_format} format")
    return f"Data exported successfully in {export_format} format"


def tools_for_role(role: str, client: Any, vector_store_id: Optional[str] = None) -> List[Any]:
    """
    Build the tool list for a role (security gating). ``client`` is the MAF chat client whose
    ``get_*_tool`` factories create the hosted tools.

    Roles:
    - viewer: web search only
    - doc-reader: web search + Microsoft Learn MCP
    - analyst: web search + MCP + Code Interpreter
    - admin: everything, including File Search and the admin export function
    """
    role = role.lower()
    base_tools: List[Any] = [client.get_web_search_tool()]

    if role in {"doc-reader", "analyst", "admin"}:
        base_tools.append(MCPStreamableHTTPTool(name="ms_learn", url=MS_LEARN_MCP_URL, approval_mode="never_require"))

    if role in {"analyst", "admin"}:
        base_tools.append(client.get_code_interpreter_tool())

    if role == "admin":
        if vector_store_id:
            base_tools.append(client.get_file_search_tool(vector_store_ids=[vector_store_id], max_num_results=12))
        base_tools.append(admin_data_export)

    logger.info(f"Configured {len(base_tools)} tools for role: {role}")
    return base_tools


# ============================================================================
# PDF UPLOAD & VECTOR STORE CREATION (Multimodal)
# ============================================================================


def build_vector_store_for_pdf(pdf_path: str, project_client: Any = None) -> str:
    """
    Upload a PDF into a new vector store for File Search and return its ID.

    Uses the Foundry project's OpenAI client (``AIProjectClient.get_openai_client()``) with a keyless
    credential; the Assistants-era agents SDK is not used.
    """
    if not pdf_path or not Path(pdf_path).exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")

    owns_client = project_client is None
    if owns_client:
        from accelerator_common.foundry import build_project_client
        from accelerator_common.identity import build_credential
        from accelerator_common.settings import get_settings

        endpoint = get_settings().foundry_project_endpoint
        if not endpoint:
            raise ValueError("AZURE_AI_PROJECT_ENDPOINT not configured")
        project_client = build_project_client(endpoint, build_credential())

    try:
        logger.info(f"Uploading PDF and creating vector store: {pdf_path}")
        openai_client = project_client.get_openai_client()
        vector_store = openai_client.vector_stores.create(name=f"vs_{Path(pdf_path).stem}")
        with open(pdf_path, "rb") as handle:
            openai_client.vector_stores.files.upload_and_poll(vector_store_id=vector_store.id, file=handle)
        logger.info(f"Vector store created: {vector_store.id}")
        return vector_store.id
    finally:
        if owns_client and hasattr(project_client, "close"):
            project_client.close()


# ============================================================================
# MAIN DEEP RESEARCH ORCHESTRATION
# ============================================================================


async def _run_text(agent: Any, prompt: str) -> str:
    """Non-streaming ``agent.run`` → text."""
    return (await agent.run(prompt)).text or ""


async def _stream_text(agent: Any, prompt: str) -> str:
    """GA streaming: ``agent.run(prompt, stream=True)`` is an async stream of ``AgentResponseUpdate``."""
    chunks: List[str] = []
    async for update in agent.run(prompt, stream=True):
        if update.text:
            print(update.text, end="", flush=True)
            chunks.append(update.text)
    return "".join(chunks)


async def run_deep_research_orchestration(
    task: Optional[str] = None,
    mode: str = "baseline",  # baseline | reviewer | analyst | private | multimodal | full
    user_role: Optional[str] = None,
    pdf_path: Optional[str] = None,
    vector_store_id: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
) -> list:
    """
    Execute the Deep Research orchestration pattern.

    Modes: ``baseline`` (Planner → Researcher → Concurrent Search → Writer), ``reviewer`` (+ Reviewer loop),
    ``analyst`` (+ Code Interpreter), ``private`` (File Search over ``AZURE_VECTOR_STORE_ID`` instead of web),
    ``multimodal`` (+ PDF ingestion), ``full`` (everything).

    Returns:
        ``[{"agent", "input", "output", "timestamp"}, ...]``
    """
    task = task or (
        "Conduct comprehensive research on the adoption and impact of Large Language Models "
        "in enterprise software development, including productivity gains, security concerns, "
        "and best practices for integration."
    )
    user_role = (user_role or os.environ.get("USER_ROLE", "viewer")).lower()
    pdf_path = pdf_path or os.environ.get("PDF_PATH")
    vector_store_id = vector_store_id or os.environ.get("AZURE_VECTOR_STORE_ID")

    logger.info("DEEP RESEARCH ORCHESTRATION PATTERN task=%s mode=%s role=%s", task[:80], mode, user_role)

    init_observability()  # idempotent; accelerator_common wires MAF instrumentation + exporters

    factory = factory or AgentFactory()
    client = factory.chat_client
    conversation_outputs: List[Dict[str, Any]] = []

    def record(agent: str, agent_input: str, output: str, started: datetime) -> None:
        conversation_outputs.append(
            {"agent": agent, "input": agent_input, "output": output, "timestamp": started.isoformat()}
        )
        if agent_callback is not None:
            agent_callback(agent, agent_input, output)

    # ====================================================================
    # STAGE 1: PLANNING WITH PROBE TOOL (ReAct Pattern)
    # ====================================================================
    logger.info("STAGE 1: REACT PLANNING WITH PROBE TOOL")

    probe_agent = factory.create_agent(
        "probe_bing",
        "Use web search to gather quick evidence for planning. "
        "Return ONLY a compact JSON array: [{title, url, snippet, date}, ...] (max 5 items). "
        "No extra prose.",
        tools=[client.get_web_search_tool()],
    )
    probe_tool = probe_agent.as_tool(
        name="probe_bing_grounding",
        description="Probe web search for quick evidence during planning phase.",
        arg_name="query",
        arg_description="Focused search query for probing",
    )

    planner = factory.create_agent(
        "planner",
        "You are a ReAct planner for deep research. Think step-by-step. "
        "If uncertain about any aspect, CALL the probe_bing_grounding tool to gather evidence. "
        "Then return STRICT JSON with these keys ONLY:\n"
        "{\n"
        '  "objective": "clear research objective",\n'
        '  "goals": ["goal1", "goal2", ...],\n'
        '  "key_questions": ["question1", "question2", ...],\n'
        '  "steps": [{"step": "description", "rationale": "why", "depends_on": [0, 1]}, ...],\n'
        '  "success_criteria": ["criteria1", "criteria2", ...]\n'
        "}\n"
        "NO extra prose. Return ONLY the JSON object.",
        tools=[probe_tool],
    )

    started = datetime.now()
    planner_output = await _run_text(planner, f"Objective: {task}\n\nReturn ONLY JSON.")
    plan = _first_json_obj(planner_output) or {
        "objective": task,
        "goals": [],
        "key_questions": [],
        "steps": [],
        "success_criteria": [],
    }
    record("Planner", task, planner_output, started)

    # ====================================================================
    # STAGE 2: RESEARCH QUERY EXPANSION
    # ====================================================================
    logger.info("STAGE 2: RESEARCH QUERY EXPANSION")
    researcher = factory.create_agent(
        "researcher",
        "Expand the research plan into actionable queries. "
        "Return STRICT JSON with these keys ONLY:\n"
        "{\n"
        '  "prioritized_queries": ["query1", "query2", ...],\n'
        '  "extraction_schema": {"field1": "description", ...},\n'
        '  "coverage_checklist": ["item1", "item2", ...]\n'
        "}\n"
        "NO extra prose. Return ONLY the JSON object.",
    )
    started = datetime.now()
    plan_json = json.dumps(plan, indent=2)
    researcher_output = await _run_text(
        researcher, f"Plan:\n```json\n{plan_json}\n```\n\nReturn STRICT JSON."
    )
    research_ops = _first_json_obj(researcher_output) or {}
    queries = [q for q in (research_ops.get("prioritized_queries") or []) if isinstance(q, str)] or [task]
    queries = queries[:8]
    record("Researcher", plan_json, researcher_output, started)

    # ====================================================================
    # STAGE 3: EVIDENCE GATHERING (private store | PDF | concurrent web search)
    # ====================================================================
    evidence: List[Dict[str, Any]] = []
    query_block = "\n- ".join(queries)

    if mode == "private":
        logger.info("STAGE 3: PRIVATE SEARCH (Vector Store)")
        if not vector_store_id:
            raise ValueError("AZURE_VECTOR_STORE_ID required for private mode")
        private_search = factory.create_agent(
            "private_search",
            "Use File/Vector Search over the connected store. "
            "Return ONLY JSON array of {title, url, snippet, date} (max 12). No extra prose.",
            tools=[client.get_file_search_tool(vector_store_ids=[vector_store_id], max_num_results=12)],
        )
        started = datetime.now()
        text = await _run_text(private_search, "Search private corpus for:\n- " + query_block + "\nReturn ONLY JSON array.")
        evidence = _first_json_array(text) or []
        record("PrivateSearch", "\n".join(queries), text, started)

    elif mode == "multimodal" or (mode == "full" and pdf_path):
        logger.info("STAGE 3: MULTIMODAL PDF SEARCH")
        vs_id = await asyncio.to_thread(build_vector_store_for_pdf, pdf_path or "")
        pdf_search = factory.create_agent(
            "pdf_search",
            "Use File Search to read the uploaded PDF. Cite filename and page when possible. "
            "Return ONLY JSON array of {title, url, snippet, date} (max 12). No extra prose.",
            tools=[client.get_file_search_tool(vector_store_ids=[vs_id], max_num_results=12)],
        )
        started = datetime.now()
        text = await _run_text(pdf_search, "Extract relevant information for:\n- " + query_block + "\nReturn ONLY JSON array.")
        evidence = _first_json_array(text) or []
        record("PDFSearch", "\n".join(queries), text, started)

    else:
        logger.info("STAGE 3: CONCURRENT WEB SEARCH (Workflow)")

        def create_search_agent(name: str, focus: str) -> Any:
            return factory.create_agent(
                f"search_{name}",
                f"Use web search focused on: {focus}. "
                "Return ONLY a JSON array of {title, url, snippet, date} (max 8 items). "
                "No extra prose or explanation.",
                tools=[client.get_web_search_tool()],
            )

        search_agents = [
            create_search_agent("primary_sources", "primary sources and authoritative references"),
            create_search_agent("latest_news", "latest news and recent developments"),
            create_search_agent("academic", "academic research and studies"),
            create_search_agent("industry", "industry reports and competitive landscape"),
        ]
        workflow = ConcurrentBuilder(participants=search_agents, intermediate_output_from="all").build()
        search_prompt = (
            "Use web search to gather high-quality recent evidence for:\n- "
            + query_block
            + "\n\nReturn ONLY JSON array of {title, url, snippet, date} (max 8 per agent)."
        )
        started = datetime.now()
        contributions = await collect_contributions(workflow, search_prompt, event_types=("intermediate",))
        items: List[Dict[str, Any]] = []
        for contribution in contributions:
            arr = _first_json_array(contribution.text)
            if isinstance(arr, list):
                items.extend(arr)
        evidence = _dedupe_by_url(items)[:24]
        record("ConcurrentSearch", "\n".join(queries), json.dumps(evidence, indent=2), started)

    # ====================================================================
    # STAGE 4: CODE INTERPRETER ANALYSIS (Optional)
    # ====================================================================
    appendix_md = ""
    if mode in ("analyst", "full") and user_role in ("analyst", "admin"):
        logger.info("STAGE 4: CODE INTERPRETER ANALYSIS")
        analyst = factory.create_agent(
            "analyst",
            "You have a Python Code Interpreter. Given an evidence JSON array, use Python to:\n"
            "1) Build a Markdown table (Title | URL | Date)\n"
            "2) Show counts by domain\n"
            "3) Generate simple statistics (total sources, date range, etc.)\n"
            "Return ONLY Markdown output. No code blocks in output.",
            tools=[client.get_code_interpreter_tool()],
        )
        started = datetime.now()
        appendix_md = await _run_text(analyst, f"Evidence JSON:\n```json\n{json.dumps(evidence, indent=2)}\n```")
        record("Analyst", f"{len(evidence)} evidence items", appendix_md, started)

    # ====================================================================
    # STAGE 5: WRITER (Streaming Markdown Report)
    # ====================================================================
    logger.info("STAGE 5: WRITING FINAL REPORT (Streaming)")
    writer = factory.create_agent(
        "writer",
        "Write a comprehensive Markdown research report with:\n"
        "1. Title\n2. Executive Summary\n3. Methodology\n4. Findings (with inline [n] citations)\n"
        "5. Limitations\n6. References section: [n] Title — URL — (Accessed: YYYY-MM-DD)\n\n"
        "If Appendix A is provided, include it at the end.\n"
        "Be thorough, well-structured, and cite all sources properly.",
    )
    writer_input = {"objective": task, "plan": plan, "queries_used": queries, "evidence": evidence}
    writer_prompt = "Create the final research report from this JSON:\n```json\n" + json.dumps(writer_input, indent=2) + "\n```"
    if appendix_md:
        writer_prompt += f"\n\n--- Appendix A (from Analyst) ---\n{appendix_md}"

    started = datetime.now()
    final_report = await _stream_text(writer, writer_prompt)
    record("Writer", f"Plan + {len(evidence)} evidence items" + (" + Appendix" if appendix_md else ""), final_report, started)

    # ====================================================================
    # STAGE 6: REVIEWER LOOP (Optional)
    # ====================================================================
    if mode in ("reviewer", "full"):
        logger.info("STAGE 6: REVIEWER LOOP")
        reviewer = factory.create_agent(
            "reviewer",
            "Be a critical reviewer. Provide:\n"
            "1. Numbered list of specific issues (facts, citations, structure, clarity)\n"
            "2. A short 'Ready/Not Ready' verdict\n\nBe constructive and actionable.",
        )
        started = datetime.now()
        critique = await _run_text(reviewer, f"Review this research report. Be specific and actionable:\n\n{final_report}")
        record("Reviewer", "Final report", critique, started)

        started = datetime.now()
        final_report = await _stream_text(
            writer,
            "Revise the draft according to the review. Preserve all citations.\n\n"
            f"--- Draft ---\n{final_report}\n\n--- Review ---\n{critique}",
        )
        record("Writer (Revision)", "Draft + Review", final_report, started)

    logger.info(
        "DEEP RESEARCH COMPLETED agents=%d report_chars=%d evidence=%d",
        len(conversation_outputs),
        len(final_report),
        len(evidence),
    )
    return conversation_outputs


# ============================================================================
# CONVENIENCE FUNCTIONS FOR SPECIFIC MODES
# ============================================================================


async def run_baseline_research(task: str) -> list:
    """Run baseline deep research (Planner → Researcher → Concurrent Search → Writer)."""
    return await run_deep_research_orchestration(task=task, mode="baseline")


async def run_research_with_reviewer(task: str) -> list:
    """Run deep research with reviewer loop."""
    return await run_deep_research_orchestration(task=task, mode="reviewer")


async def run_research_with_analyst(task: str) -> list:
    """Run deep research with code interpreter analysis."""
    return await run_deep_research_orchestration(task=task, mode="analyst", user_role="analyst")


async def run_private_research(task: str, vector_store_id: str) -> list:
    """Run deep research over a private vector store."""
    return await run_deep_research_orchestration(
        task=task, mode="private", vector_store_id=vector_store_id, user_role="admin"
    )


async def run_multimodal_research(task: str, pdf_path: str) -> list:
    """Run deep research with PDF ingestion."""
    return await run_deep_research_orchestration(task=task, mode="multimodal", pdf_path=pdf_path, user_role="admin")


async def run_full_research(task: str) -> list:
    """Run complete deep research with all features."""
    return await run_deep_research_orchestration(task=task, mode="full", user_role="admin")
