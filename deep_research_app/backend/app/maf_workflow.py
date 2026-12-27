"""
Microsoft Agent Framework (GA) research workflow for Deep Research.

A graph of five executors with a fan-out / fan-in step, built on the installed GA framework
(``Agent`` / ``WorkflowBuilder(start_executor=...)`` / ``event.type``) over the shared
``accelerator_common`` runtime (keyless Entra credential, APIM AI gateway, ``x-model-role``, ``store=False``):

    planner -> researcher_0..N (parallel, multi-query) -> synthesizer -> reviewer -> summarizer

Evidence is real or absent, never invented:

* uploaded documents (``document_context``) are always used when supplied;
* web results come from the real Tavily fallback only when it is configured and permitted
  (``TavilySearchService.available``); otherwise the run uses the uploaded documents alone, and a run with
  neither evidence source fails fast with an explicit error instead of letting the model answer unsupported;
* model, search and graph failures surface as typed errors / ``status="failed"`` - the old "default plan" and
  "Error occurred during research" text substitutions are gone. Only the optional editing (reviewer) and
  summary steps degrade, and they say so in ``metadata["warnings"]``.

Privacy: logs carry ids, counts and lengths only - never the topic, queries, filenames or document content.
"""

import inspect
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import structlog
from accelerator_common.foundry import ModelRole
from agent_framework import Executor, WorkflowBuilder, WorkflowContext, handler
from typing_extensions import Never

from .services.research_runtime import ResearchModelError, ResearchRuntime, parse_json_value
from .services.tavily_search_service import (
    TavilySearchError,
    TavilySearchService,
    TavilyUnavailableError,
    ensure_source_dict,
    ensure_sources_dict,
)

logger = structlog.get_logger(__name__)


def _utcnow() -> datetime:
    """Timezone-aware UTC now (``datetime.utcnow`` is naive and deprecated)."""
    return datetime.now(timezone.utc)


class ResearchEvidenceError(RuntimeError):
    """The run has no evidence to work from, or an area produced none. Never carries user content."""


#: Exceptions whose message is content-free by construction and therefore safe to show to the caller.
_SAFE_ERROR_TYPES = frozenset(
    {"ResearchModelError", "ResearchEvidenceError", "ResearchConfigError", "TavilyUnavailableError"}
)

#: Heuristic confidence assigned to a researched area. It keeps the response shape stable
#: (``metadata.quality_score``) and is NOT a measured or evaluated quality score.
_AREA_CONFIDENCE = 0.85

_DEFAULT_AREAS = [
    "Core concepts and fundamentals",
    "Current state and recent developments",
    "Practical applications and use cases",
]

_NO_WEB_NOTE = "No web search results are available for this run (the web search fallback is not enabled)."
_WEB_FAILED_NOTE = "Web search failed for this query; only the uploaded documents above are available."


# ============================================================
# Stage -> model role mapping
# ============================================================

@dataclass(frozen=True)
class StageRoles:
    """Model role used by each workflow stage."""

    planner: ModelRole = ModelRole.PLANNER
    researcher: ModelRole = ModelRole.SPECIALIST
    synthesizer: ModelRole = ModelRole.SYNTHESIZER
    reviewer: ModelRole = ModelRole.SYNTHESIZER
    summarizer: ModelRole = ModelRole.SPECIALIST

    @classmethod
    def uniform(cls, role: ModelRole) -> "StageRoles":
        """One role for every stage (an explicit UI model selection applies to the whole run)."""
        return cls(planner=role, researcher=role, synthesizer=role, reviewer=role, summarizer=role)

    @classmethod
    def for_model(cls, runtime: ResearchRuntime, model: Optional[str]) -> "StageRoles":
        """An explicit deployment selection applies to the whole run; otherwise each stage uses its role."""
        if model and str(model).strip():
            return cls.uniform(runtime.role_for_deployment(model))
        return cls()


# ============================================================
# Message Types for Type-Safe Communication
# ============================================================

@dataclass
class ResearchRequest:
    """Initial research request message."""
    topic: str
    execution_id: str
    max_sources: int = 5
    timestamp: datetime = field(default_factory=_utcnow)
    document_context: str = ""
    document_sources: Optional[List[Dict[str, str]]] = None

    def __post_init__(self):
        if self.document_sources is None:
            self.document_sources = []


@dataclass
class ResearchPlan:
    """Research plan output from planner."""
    topic: str
    execution_id: str
    research_areas: List[str]
    strategy: str
    estimated_duration: int  # minutes
    timestamp: datetime = field(default_factory=_utcnow)
    document_context: str = ""
    document_sources: Optional[List[Dict[str, str]]] = None

    def __post_init__(self):
        if self.document_sources is None:
            self.document_sources = []


@dataclass
class ResearchFindings:
    """Research findings from individual research tasks.

    ``skipped=True`` is the marker a researcher with no assigned area sends so the fan-in can complete
    (the fan-in edge waits for a message from EVERY researcher); it carries no findings.
    """
    topic: str
    execution_id: str
    area: str
    findings: str
    sources: List[Any]  # List of Source objects or dicts
    confidence: float  # 0.0 to 1.0
    timestamp: datetime = field(default_factory=_utcnow)
    skipped: bool = False
    warnings: List[str] = field(default_factory=list)


@dataclass
class SynthesizedReport:
    """Synthesized report from all findings."""
    topic: str
    execution_id: str
    report: str
    findings_count: int
    quality_score: float  # 0.0 to 1.0
    timestamp: datetime = field(default_factory=_utcnow)
    warnings: List[str] = field(default_factory=list)
    sources: List[Dict[str, Any]] = field(default_factory=list)  # de-duplicated, real retrieved sources


@dataclass
class ReviewedReport:
    """Reviewed and validated report."""
    topic: str
    execution_id: str
    final_report: str
    validation_notes: str
    quality_score: float
    timestamp: datetime = field(default_factory=_utcnow)
    warnings: List[str] = field(default_factory=list)
    sources: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class FinalOutput:
    """Final output with executive summary."""
    topic: str
    execution_id: str
    final_report: str
    executive_summary: str
    metadata: Dict[str, Any]
    timestamp: datetime = field(default_factory=_utcnow)
    sources: List[Dict[str, Any]] = field(default_factory=list)  # title / url / source_type only


# ============================================================
# Prompts (unchanged from the pre-GA workflow)
# ============================================================

PLANNER_SYSTEM_PROMPT = """You are an expert research planner.
Create comprehensive research plans by breaking down topics into key areas to investigate.
Identify 3-5 specific research areas that need to be explored.
Be strategic and thorough."""

RESEARCHER_SYSTEM_PROMPT = """You are an expert researcher.
Analyze web search results and synthesize comprehensive findings with proper citations.
Be factual, cite sources using [1], [2] format, and provide well-structured insights."""

QUERY_GENERATOR_SYSTEM_PROMPT = "You are a research query generator. Return only valid JSON."

SYNTHESIZER_SYSTEM_PROMPT = """You are an expert research synthesizer and technical writer.
Create comprehensive, well-structured reports that integrate multiple research findings.
Use clear sections, cite sources, and provide actionable insights."""

REVIEWER_SYSTEM_PROMPT = """You are an expert research editor.
Your job is to take research content and enhance it - improve clarity, fix formatting, ensure logical flow, add structure.
PRESERVE all the research findings and content, especially the Sources section.
Return the IMPROVED REPORT, not feedback on it."""

SUMMARIZER_SYSTEM_PROMPT = """You are an expert at extracting key insights from research reports and creating compelling executive summaries.
Focus on the KEY FINDINGS, not meta-commentary about the report quality."""


def parse_research_areas(text: str) -> List[str]:
    """Parse ``N. Area name: why`` lines from the planner reply (empty list when none match)."""
    areas: List[str] = []
    for line in (text or "").split("\n"):
        if line.strip() and any(line.startswith(f"{i}.") for i in range(1, 10)):
            area = line.split(":", 1)[0].strip()
            area = area[area.find(".") + 1:].strip().strip("*_` ")
            if area:
                areas.append(area)
    return areas


_SOURCES_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*[*_]*\s*(sources|references)\b", re.IGNORECASE | re.MULTILINE)


def public_source(source: Dict[str, Any]) -> Dict[str, Any]:
    """Citation-safe view of a source: where it came from, never the retrieved/uploaded content."""
    return {
        "title": source.get("title") or source.get("filename") or "Untitled",
        "url": source.get("url") or source.get("file_path") or source.get("file_id") or "",
        "source_type": source.get("source_type") or "web",
    }


def ensure_sources_section(report: str, sources: List[Dict[str, Any]]) -> tuple:
    """Return ``(report, appended)`` guaranteeing the report ends with a real source list.

    The model is instructed to write a ``## Sources`` section; if it (or the editing pass) dropped it, the
    section is rebuilt from the retrieved sources so every report stays source-linked. Nothing is invented:
    entries come only from sources that were actually retrieved or uploaded.
    """
    if not sources or _SOURCES_HEADING.search(report or ""):
        return report, False
    lines = ["", "", "## Sources", ""]
    for idx, source in enumerate(sources, 1):
        public = public_source(source)
        lines.append(f"[{idx}] {public['title']}")
        if public["url"]:
            lines.append(f"    {public['url']}")
        lines.append("")
    return (report or "").rstrip() + "\n".join(lines).rstrip() + "\n", True


# ============================================================
# Custom Executors
# ============================================================

class ResearchPlannerExecutor(Executor):
    """
    Executor that creates a comprehensive research plan.

    Input: ResearchRequest
    Output: ResearchPlan
    """

    def __init__(
        self,
        runtime: ResearchRuntime,
        role: ModelRole,
        executor_id: str = "planner",
        max_areas: int = 5,
    ):
        super().__init__(id=executor_id)
        self._runtime = runtime
        self._max_areas = max(1, int(max_areas))
        self._agent = runtime.build_agent(
            role,
            name="research_planner",
            instructions=PLANNER_SYSTEM_PROMPT,
            temperature=0.7,
            max_tokens=1500,
        )

    @handler
    async def run(
        self,
        request: ResearchRequest,
        ctx: WorkflowContext[ResearchPlan]
    ) -> None:
        """Create research plan from request."""
        logger.info(f"[{self.id}] Creating research plan", topic_chars=len(request.topic))

        # Build prompt
        prompt = f"""Create a comprehensive research plan for the topic: "{request.topic}"

Break down the research into 3-5 key areas to investigate.
For each area, explain why it's important to understanding the topic.

Provide your response in this format:
RESEARCH AREAS:
1. [Area name]: [Why it's important]
2. [Area name]: [Why it's important]
...

STRATEGY:
[Overall research strategy]

ESTIMATED DURATION:
[Estimated time in minutes]"""

        # A model failure propagates (ResearchModelError) and fails the run; it is never replaced by a
        # canned plan.
        result_text = await self._runtime.run_text(self._agent, prompt, purpose="research planning")

        research_areas = parse_research_areas(result_text)
        if not research_areas:
            # The model answered but not in the requested list format: use the generic areas (the topic
            # is still part of every downstream query).
            logger.warning(f"[{self.id}] Planner reply had no parsable areas; using generic areas")
            research_areas = list(_DEFAULT_AREAS)
        research_areas = research_areas[: self._max_areas]

        plan = ResearchPlan(
            topic=request.topic,
            execution_id=request.execution_id,
            research_areas=research_areas,
            strategy=result_text,
            estimated_duration=len(research_areas) * 2,  # 2 min per area
            document_context=request.document_context,
            document_sources=request.document_sources
        )

        logger.info(f"[{self.id}] Research plan created", areas=len(plan.research_areas))

        # Send to next executors
        await ctx.send_message(plan)


class ResearchExecutor(Executor):
    """
    Executor that performs multi-query deep research on a specific area.
    Uses the (optional) Tavily web search and/or the uploaded document context.

    Input: ResearchPlan
    Output: ResearchFindings (a ``skipped`` marker when no area is assigned to this researcher)
    """

    def __init__(
        self,
        area_index: int,
        runtime: ResearchRuntime,
        role: ModelRole,
        tavily_service: Optional[TavilySearchService] = None,
        executor_id: Optional[str] = None,
        queries_per_area: int = 2,
        results_per_query: int = 5
    ):
        super().__init__(id=executor_id or f"researcher_{area_index}")
        self.area_index = area_index
        self._runtime = runtime
        self.tavily_service = tavily_service
        self.queries_per_area = queries_per_area
        self.results_per_query = results_per_query
        self._query_agent = runtime.build_agent(
            role,
            name=f"query_generator_{area_index}",
            instructions=QUERY_GENERATOR_SYSTEM_PROMPT,
            temperature=0.7,
            max_tokens=500,
        )
        self._research_agent = runtime.build_agent(
            role,
            name=f"researcher_{area_index}",
            instructions=RESEARCHER_SYSTEM_PROMPT,
            temperature=0.7,
            max_tokens=2000,
        )

    @property
    def _web_available(self) -> bool:
        return bool(self.tavily_service and self.tavily_service.available)

    async def _generate_queries(self, plan: ResearchPlan, area: str) -> List[str]:
        query_generation_prompt = f"""Generate {self.queries_per_area} specific, focused search queries to research the following aspect of "{plan.topic}":

Research Area: {area}

Requirements:
- Each query should be specific and searchable (under 300 characters)
- Queries should cover different angles of this research area
- Make queries focused enough to get quality results
- Return ONLY a JSON array of query strings, nothing else

Example format:
["query 1", "query 2"]
"""
        queries_text = await self._runtime.run_text(
            self._query_agent, query_generation_prompt, purpose="research query generation"
        )
        try:
            parsed = parse_json_value(queries_text)
        except ValueError:
            parsed = None
        queries = [q.strip() for q in parsed if isinstance(q, str) and q.strip()] if isinstance(parsed, list) else []
        return queries or [f"{plan.topic} {area}"]

    async def _web_context(self, query: str, area: str, warnings: List[str]) -> tuple:
        """Return ``(context, sources)``: real Tavily results, or an explicit note when there are none."""
        if not self._web_available:
            return _NO_WEB_NOTE, []
        try:
            results = await self.tavily_service.search_and_format(
                query=query,
                research_goal=area,
                max_results=self.results_per_query
            )
        except (TavilySearchError, TavilyUnavailableError) as exc:
            # Explicit and visible: the failure is recorded in the run metadata, not hidden.
            logger.warning(f"[{self.id}] Web search failed", error_type=type(exc).__name__)
            warnings.append(f"{self.id}: web search failed ({type(exc).__name__}); continued without web results")
            return _WEB_FAILED_NOTE, []
        return results["context"], ensure_sources_dict(results["sources"])

    @handler
    async def run(
        self,
        plan: ResearchPlan,
        ctx: WorkflowContext[ResearchFindings]
    ) -> None:
        """Perform multi-query deep research on assigned area."""

        # The fan-in waits for a message from EVERY researcher. An unassigned researcher must still send
        # one (an explicit "skipped" marker), otherwise the run would end with no output.
        if self.area_index >= len(plan.research_areas):
            logger.info(
                f"[{self.id}] No area assigned",
                index=self.area_index,
                total_areas=len(plan.research_areas)
            )
            await ctx.send_message(
                ResearchFindings(
                    topic=plan.topic,
                    execution_id=plan.execution_id,
                    area="",
                    findings="",
                    sources=[],
                    confidence=0.0,
                    skipped=True,
                )
            )
            return

        area = plan.research_areas[self.area_index]
        logger.info(
            f"[{self.id}] Researching area with multi-query approach",
            area_index=self.area_index,
            queries=self.queries_per_area,
            web_search=self._web_available,
            has_documents=bool(plan.document_context),
        )

        warnings: List[str] = []
        queries = await self._generate_queries(plan, area)

        # Execute each query and aggregate findings
        area_findings: List[str] = []
        area_sources: List[Any] = []

        for query_idx, query in enumerate(queries[:self.queries_per_area]):
            logger.info(f"[{self.id}] Executing query {query_idx+1}/{len(queries)}", query_chars=len(query))

            context, sources = await self._web_context(query, area, warnings)

            if not sources and not plan.document_context:
                # No evidence at all for this query: skip it rather than asking the model to answer
                # without sources.
                warnings.append(f"{self.id}: query {query_idx + 1} produced no evidence and was skipped")
                continue

            # Combine document context with web search context if available
            combined_context = context
            if plan.document_context:
                combined_context = f"""## Uploaded Research Documents
{plan.document_context}
---
## Web Search Results
{context}"""

            # Synthesize findings with citations
            synthesis_prompt = f"""Based on the following search results for "{query}":

<CONTEXT>
{combined_context}
</CONTEXT>

Extract key learnings and insights. Be concise but information-dense.
Include citations using [1], [2] format from the context above.
Focus on factual information, metrics, and specific details."""

            findings = await self._runtime.run_text(
                self._research_agent, synthesis_prompt, purpose="research synthesis"
            )
            area_findings.append(f"Query: {query}\n{findings}")
            area_sources.extend(sources)

            logger.info(f"[{self.id}] Query {query_idx+1} completed", sources_count=len(sources))

        if not area_findings:
            raise ResearchEvidenceError(
                f"No evidence could be gathered for research area {self.area_index + 1}: "
                "upload documents or enable the web search fallback"
            )

        # Aggregate all findings for this area
        aggregated_findings_text = "\n\n".join(area_findings)

        # Add document sources if available (only once per executor, not per query)
        if plan.document_sources:
            area_sources.extend(ensure_sources_dict(plan.document_sources))

        findings_obj = ResearchFindings(
            topic=plan.topic,
            execution_id=plan.execution_id,
            area=area,
            findings=aggregated_findings_text,
            sources=area_sources,  # web sources + document sources
            confidence=_AREA_CONFIDENCE,  # heuristic placeholder, not a measured score
            warnings=warnings,
        )

        web_sources_count = sum(1 for s in area_sources if ensure_source_dict(s).get("source_type") != "document")
        document_sources_count = sum(1 for s in area_sources if ensure_source_dict(s).get("source_type") == "document")
        logger.info(
            f"[{self.id}] Research completed",
            area_index=self.area_index,
            web_sources=web_sources_count,
            document_sources=document_sources_count
        )

        await ctx.send_message(findings_obj)


class SynthesizerExecutor(Executor):
    """
    Executor that synthesizes all research findings into a comprehensive report.

    Input: List[ResearchFindings]
    Output: SynthesizedReport
    """

    def __init__(self, runtime: ResearchRuntime, role: ModelRole, executor_id: str = "synthesizer"):
        super().__init__(id=executor_id)
        self._runtime = runtime
        self._agent = runtime.build_agent(
            role,
            name="research_synthesizer",
            instructions=SYNTHESIZER_SYSTEM_PROMPT,
            temperature=0.7,
            max_tokens=4000,
        )

    @handler
    async def run(
        self,
        findings_list: List[ResearchFindings],
        ctx: WorkflowContext[SynthesizedReport]
    ) -> None:
        """Synthesize all findings into comprehensive report with sources."""
        # Researchers without an assigned area send a "skipped" marker so the fan-in can complete.
        findings_list = [f for f in findings_list if not f.skipped]
        logger.info(f"[{self.id}] Synthesizing report", findings_count=len(findings_list))

        if not findings_list:
            raise ResearchEvidenceError("No research findings were produced to synthesize")

        # Get topic from first finding
        topic = findings_list[0].topic
        execution_id = findings_list[0].execution_id

        # Compile all findings and collect sources
        compiled_findings = ""
        all_sources: List[Dict[str, Any]] = []
        warnings: List[str] = []

        for idx, finding in enumerate(findings_list, 1):
            compiled_findings += f"\n\n## Research Area {idx}: {finding.area}\n"
            compiled_findings += f"Confidence: {finding.confidence:.0%}\n\n"
            compiled_findings += finding.findings
            all_sources.extend(ensure_sources_dict(finding.sources))
            warnings.extend(finding.warnings)

        # Deduplicate sources by URL
        unique_sources: List[Dict[str, Any]] = []
        seen_identifiers = set()
        for source in all_sources:
            source_data = ensure_source_dict(source)
            identifier = (
                source_data.get("url")
                or source_data.get("file_id")
                or source_data.get("id")
                or source_data.get("title")
                or str(source_data)
            )
            if identifier and identifier not in seen_identifiers:
                seen_identifiers.add(identifier)
                unique_sources.append(source_data)

        logger.info(
            f"[{self.id}] Collected sources",
            unique_sources=len(unique_sources),
            total_sources=len(all_sources),
        )

        # Format sources list
        sources_list = "\n".join([
            f"[{idx+1}] {source.get('title') or source.get('filename') or 'Unknown Source'}\n    {source.get('url') or source.get('file_path') or source.get('file_id') or 'N/A'}"
            for idx, source in enumerate(unique_sources)
        ])

        # Create synthesis prompt with explicit sources requirement
        synthesis_prompt = f"""Synthesize the following research findings into a comprehensive, well-structured report about: "{topic}"

Research Findings:
{compiled_findings}

Sources ({len(unique_sources)} total):
{sources_list}

CRITICAL REQUIREMENT - SOURCES SECTION:
You MUST include a complete "## Sources" or "## References" section at the END of your report.
List ALL {len(unique_sources)} sources using this exact format:

## Sources

[1] Source Title
    URL

[2] Source Title
    URL

(etc. for all {len(unique_sources)} sources)

DO NOT skip the sources section. It is MANDATORY.

Create a report with the following structure:
1. Introduction
2. Key Findings (organized by theme, not by source)
3. Analysis and Insights
4. Implications
5. Conclusion
6. **Sources** (MANDATORY - use the numbered list provided above)

Make the report comprehensive, coherent, and cite sources using [1], [2] format in the text."""

        report_text = await self._runtime.run_text(self._agent, synthesis_prompt, purpose="report synthesis")

        # Keep the report source-linked even if the model omitted the mandatory section.
        report_text, rebuilt = ensure_sources_section(report_text, unique_sources)
        if rebuilt:
            warnings.append(f"{self.id}: sources section was missing and was rebuilt from retrieved sources")

        # Heuristic score from the (heuristic) area confidences; not an evaluation result.
        avg_confidence = sum(f.confidence for f in findings_list) / len(findings_list)
        quality_score = min(avg_confidence * 1.1, 1.0)  # Slight boost for synthesis

        report = SynthesizedReport(
            topic=topic,
            execution_id=execution_id,
            report=report_text,
            findings_count=len(findings_list),
            quality_score=quality_score,
            warnings=warnings,
            sources=unique_sources,
        )

        logger.info(
            f"[{self.id}] Report synthesized",
            quality_score=f"{quality_score:.0%}",
            sources_count=len(unique_sources)
        )

        await ctx.send_message(report)


class ReviewerExecutor(Executor):
    """
    Executor that enhances and refines the synthesized report.

    Input: SynthesizedReport
    Output: ReviewedReport
    """

    def __init__(self, runtime: ResearchRuntime, role: ModelRole, executor_id: str = "reviewer"):
        super().__init__(id=executor_id)
        self._runtime = runtime
        self._agent = runtime.build_agent(
            role,
            name="research_reviewer",
            instructions=REVIEWER_SYSTEM_PROMPT,
            temperature=0.5,  # lower temperature for enhancement (omitted on reasoning models)
            max_tokens=4000,
        )

    @handler
    async def run(
        self,
        report: SynthesizedReport,
        ctx: WorkflowContext[ReviewedReport]
    ) -> None:
        """Enhance and refine the report."""
        logger.info(f"[{self.id}] Enhancing report", quality=f"{report.quality_score:.0%}")

        review_prompt = f"""Take the research report and enhance it - improve clarity, structure, and flow while preserving all content.

Topic: {report.topic}

Report:
{report.report}

CRITICAL: The Sources/References section MUST be preserved in full. Do not remove or modify the sources.

Return the ENHANCED REPORT with improved clarity and structure, not commentary about it."""

        try:
            result_text = await self._runtime.run_text(self._agent, review_prompt, purpose="report review")
        except ResearchModelError as exc:
            # The editing pass is optional polish: keep the (real) synthesized report and say so.
            logger.error(f"[{self.id}] Review step failed", error_type=type(exc).__name__)
            reviewed = ReviewedReport(
                topic=report.topic,
                execution_id=report.execution_id,
                final_report=report.report,
                validation_notes="Review step failed; the synthesized report is returned unreviewed",
                quality_score=report.quality_score,
                warnings=[*report.warnings, f"{self.id}: review step failed ({type(exc).__name__})"],
                sources=report.sources,
            )
            await ctx.send_message(reviewed)
            return

        # Use the enhanced report directly (no parsing needed)
        final_report = result_text.strip()
        validation_notes = "Report enhanced for clarity and structure"
        warnings = list(report.warnings)

        # The editor is told to keep the Sources section; if it dropped it, rebuild it from the retrieved
        # sources so the report stays source-linked (never from invented entries).
        final_report, rebuilt = ensure_sources_section(final_report, report.sources)
        if rebuilt:
            warnings.append(f"{self.id}: sources section was missing after review and was rebuilt from retrieved sources")

        # Improve (heuristic) quality score slightly after enhancement
        new_quality_score = min(report.quality_score * 1.05, 1.0)

        reviewed = ReviewedReport(
            topic=report.topic,
            execution_id=report.execution_id,
            final_report=final_report,
            validation_notes=validation_notes,
            quality_score=new_quality_score,
            warnings=warnings,
            sources=report.sources,
        )

        logger.info(f"[{self.id}] Enhancement completed", quality=f"{new_quality_score:.0%}")

        await ctx.send_message(reviewed)


class SummarizerExecutor(Executor):
    """
    Executor that creates an executive summary.

    Input: ReviewedReport
    Output: FinalOutput (yielded as the workflow output)
    """

    def __init__(self, runtime: ResearchRuntime, role: ModelRole, executor_id: str = "summarizer"):
        super().__init__(id=executor_id)
        self._runtime = runtime
        self._agent = runtime.build_agent(
            role,
            name="research_summarizer",
            instructions=SUMMARIZER_SYSTEM_PROMPT,
            temperature=0.5,
            max_tokens=500,
        )

    @handler
    async def run(
        self,
        reviewed: ReviewedReport,
        ctx: WorkflowContext[Never, FinalOutput]
    ) -> None:
        """Create executive summary of key findings."""
        logger.info(f"[{self.id}] Creating executive summary")

        summary_prompt = f"""Extract and present the key findings from the research report in a concise executive summary.

Topic: {reviewed.topic}

Full Report:
{reviewed.final_report}

Return the SUMMARY OF FINDINGS, not an evaluation of report quality.

Create an executive summary that:
1. Highlights the most important research findings (3-5 key points)
2. Provides actionable insights
3. Is no more than 300 words
4. Uses clear, accessible language
5. Focuses on WHAT was found, not how good the report is"""

        warnings = list(reviewed.warnings)
        try:
            exec_summary = await self._runtime.run_text(self._agent, summary_prompt, purpose="executive summary")
        except ResearchModelError as exc:
            # The summary is optional: deliver the complete report with an explicit notice.
            logger.error(f"[{self.id}] Summary step failed", error_type=type(exc).__name__)
            exec_summary = "Executive summary unavailable: the summarization step failed."
            warnings.append(f"{self.id}: summary step failed ({type(exc).__name__})")

        metadata: Dict[str, Any] = {
            "quality_score": reviewed.quality_score,
            "workflow_type": "maf-workflow",
            "completed_at": _utcnow().isoformat(),
        }
        if warnings:
            metadata["warnings"] = warnings

        final = FinalOutput(
            topic=reviewed.topic,
            execution_id=reviewed.execution_id,
            final_report=reviewed.final_report,
            executive_summary=exec_summary,
            metadata=metadata,
            sources=[public_source(s) for s in reviewed.sources],
        )

        logger.info(f"[{self.id}] Executive summary created")

        # Yield as final workflow output
        await ctx.yield_output(final)


# ============================================================
# Workflow Builder
# ============================================================

async def create_research_workflow(
    runtime: ResearchRuntime,
    tavily_service: Optional[TavilySearchService] = None,
    model: Optional[str] = None,
    max_research_areas: int = 3,
    queries_per_area: int = 2,
    results_per_query: int = 5
):
    """
    Create a MAF workflow for deep research with multi-query approach.

    Workflow Structure:
    1. Planner creates research plan
    2. Fan-out to multiple researchers (parallel, each using multi-query)
    3. Fan-in to synthesizer
    4. Sequential enhancement and summarization

    Args:
        runtime: GA model runtime (keyless, via the APIM gateway)
        tavily_service: Optional Tavily web fallback (used only when ``available``)
        model: Optional UI-selected deployment; applies to every stage. ``None`` uses each stage's role.
        max_research_areas: Maximum number of parallel research tasks
        queries_per_area: Number of queries per research area (for deep research)
        results_per_query: Number of results per query

    Returns:
        Configured workflow ready for execution
    """
    logger.info("Building MAF research workflow with multi-query deep research")

    roles = StageRoles.for_model(runtime, model)

    # Create executors
    planner = ResearchPlannerExecutor(runtime, roles.planner, "planner", max_areas=max_research_areas)

    # Create multiple researchers for parallel execution with multi-query
    researchers = [
        ResearchExecutor(
            i,
            runtime,
            roles.researcher,
            tavily_service,
            f"researcher_{i}",
            queries_per_area=queries_per_area,
            results_per_query=results_per_query
        )
        for i in range(max_research_areas)
    ]

    synthesizer = SynthesizerExecutor(runtime, roles.synthesizer, "synthesizer")
    reviewer = ReviewerExecutor(runtime, roles.reviewer, "reviewer")
    summarizer = SummarizerExecutor(runtime, roles.summarizer, "summarizer")

    # Build workflow graph
    workflow = (
        WorkflowBuilder(start_executor=planner)
        # Fan-out: Send plan to all researchers
        .add_fan_out_edges(planner, researchers)
        # Fan-in: Collect all findings to synthesizer
        .add_fan_in_edges(researchers, synthesizer)
        # Sequential processing
        .add_edge(synthesizer, reviewer)
        .add_edge(reviewer, summarizer)
        .build()
    )

    logger.info(
        "MAF research workflow built",
        executors=1 + len(researchers) + 3,  # planner + researchers + 3 final
        parallel_researchers=len(researchers)
    )

    return workflow


# ============================================================
# Execution Function
# ============================================================

def _failure_text(details: Any) -> str:
    """Caller-safe text for a ``failed`` workflow event (typed, content-free messages only)."""
    error_type = getattr(details, "error_type", None) or "WorkflowError"
    executor_id = getattr(details, "executor_id", None) or "workflow"
    message = getattr(details, "message", None) or ""
    if error_type in _SAFE_ERROR_TYPES and message:
        return f"{error_type} in {executor_id}: {message}"
    return f"{error_type} in {executor_id}"


async def _notify(progress_callback: Optional[Callable[..., Any]], status: str, executor_id: str) -> None:
    """Call the progress callback; a faulty callback never aborts the research run."""
    if not progress_callback:
        return
    try:
        result = progress_callback(status, executor_id)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:  # noqa: BLE001 - progress reporting is best-effort
        logger.warning("Progress callback failed", error_type=type(exc).__name__)


async def execute_maf_workflow_research(
    topic: str,
    execution_id: str,
    runtime: ResearchRuntime,
    tavily_service: Optional[TavilySearchService] = None,
    model: Optional[str] = None,
    max_sources: int = 5,
    queries_per_area: int = 2,
    results_per_query: int = 5,
    progress_callback: Optional[Callable[[str, str], Awaitable[None]]] = None,
    document_context: str = "",
    document_sources: Optional[List[Dict[str, str]]] = None
) -> Dict[str, Any]:
    """
    Execute research using MAF workflow with multi-query deep research.

    Args:
        topic: Research topic
        execution_id: Unique execution ID
        runtime: GA model runtime
        tavily_service: Optional Tavily web fallback
        model: Optional UI-selected deployment (applies to every stage)
        max_sources: Maximum sources per research area (calculated from queries * results)
        queries_per_area: Number of queries per research area
        results_per_query: Number of results per query
        progress_callback: Optional async callback for progress updates
        document_context: Optional pre-uploaded document context
        document_sources: Optional list of document sources

    Returns:
        Dictionary with research results (``status`` is ``completed``, ``no_output`` or ``failed``)
    """
    web_available = bool(tavily_service and tavily_service.available)
    logger.info(
        "Starting MAF workflow research with multi-query",
        execution_id=execution_id,
        topic_chars=len(topic or ""),
        queries_per_area=queries_per_area,
        results_per_query=results_per_query,
        has_documents=bool(document_context),
        web_search=web_available,
    )

    results: Dict[str, Any] = {
        "execution_id": execution_id,
        "topic": topic,
        "workflow_type": "maf-workflow",
        "started_at": _utcnow().isoformat(),
        "events": []
    }

    # Fail fast, explicitly, when there is nothing to ground the research in.
    if not document_context and not web_available:
        reason = (
            tavily_service.unavailable_reason if tavily_service is not None
            else "no web search service is configured"
        )
        results.update({
            "status": "failed",
            "error": (
                "No evidence source is available for this research run: upload documents, or enable the "
                f"web search fallback ({reason})."
            ),
            "completed_at": _utcnow().isoformat(),
        })
        logger.error("MAF workflow research has no evidence source", execution_id=execution_id)
        return results

    try:
        # Create workflow with multi-query configuration
        workflow = await create_research_workflow(
            runtime=runtime,
            tavily_service=tavily_service,
            model=model,
            max_research_areas=3,  # 3 parallel researchers
            queries_per_area=queries_per_area,
            results_per_query=results_per_query
        )

        # Create initial request
        request = ResearchRequest(
            topic=topic,
            execution_id=execution_id,
            max_sources=max_sources,
            document_context=document_context or "",
            document_sources=document_sources or []
        )

        final_output: Optional[FinalOutput] = None
        failure: Optional[str] = None

        # Stream workflow execution
        async for event in workflow.run(request, stream=True):
            event_type = str(getattr(event, "type", "unknown"))
            event_info: Dict[str, Any] = {
                "type": event_type,
                "timestamp": _utcnow().isoformat()
            }

            if event_type == "output":
                event_info["executor_id"] = getattr(event, "executor_id", None)
                event_info["data_type"] = type(event.data).__name__
                logger.info(
                    "Workflow event",
                    executor=event_info["executor_id"],
                    data_type=event_info["data_type"]
                )

                # Check if it's the final output
                if isinstance(event.data, FinalOutput):
                    final_output = event.data

            elif event_type == "executor_completed":
                event_info["status"] = "executor_completed"
                executor_id = getattr(event, "executor_id", None) or "unknown"
                event_info["executor_id"] = executor_id
                logger.info("Executor completed", executor_id=executor_id)

                # Call progress callback if provided
                await _notify(progress_callback, "executor_completed", executor_id)

            elif event_type == "executor_failed":
                event_info["status"] = "executor_failed"
                event_info["executor_id"] = getattr(event, "executor_id", None)

            elif event_type == "failed":
                event_info["status"] = "failed"
                failure = _failure_text(getattr(event, "details", None))
                logger.error("Workflow failed", failure=failure)

            results["events"].append(event_info)

        if failure is not None:
            results["status"] = "failed"
            results["error"] = failure
            results["completed_at"] = _utcnow().isoformat()
        elif final_output:
            # Extract final results
            results.update({
                "final_report": final_output.final_report,
                "executive_summary": final_output.executive_summary,
                "sources": final_output.sources,
                "metadata": final_output.metadata,
                "completed_at": _utcnow().isoformat(),
                "status": "completed"
            })
        else:
            results["status"] = "no_output"
            results["error"] = "Workflow completed but no final output received"

        logger.info(
            "MAF workflow research completed",
            execution_id=execution_id,
            status=results.get("status")
        )

        return results

    except Exception as e:
        # Only typed, content-free messages are surfaced to the caller; anything else reports its type.
        error_type = type(e).__name__
        logger.error("MAF workflow research failed", execution_id=execution_id, error_type=error_type)
        results.update({
            "status": "failed",
            "error": f"{error_type}: {e}" if error_type in _SAFE_ERROR_TYPES else error_type,
            "completed_at": _utcnow().isoformat(),
        })
        return results
