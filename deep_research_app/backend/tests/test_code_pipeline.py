"""The code-based research pipeline (``main.execute_research_programmatically``) - UNIT-TEST DOUBLES.

What runs for real here: the app's own control flow - the planner / writer / editor / summarizer GA agents behind
the real ``ResearchOrchestrator``, the per-aspect query and synthesis loop, the gap-analysis / self-refinement /
validation / multi-pass layers, the multi-perspective and fact-check layers, the source-linking guarantee, the
failure handling and the progress bookkeeping.

What is doubled: the chat model (:class:`Script`, a persona-routed local function that returns fixed strings - it
says NOTHING about model quality), Tavily (``httpx.MockTransport``), Cosmos and Blob Storage (the in-memory doubles
of the shared harness). A passing test is therefore evidence about the app's grounding rules, failure handling and
orchestration - not about Azure services, a model, evaluation results or a deployed app.
"""

from __future__ import annotations

import itertools
import json
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
import pytest
from accelerator_common.foundry import ModelRole
from app_harness import DEV_USER_ID, put_execution, store_document, wire
from conftest import _PLAN_REPLY, _user_text, persona_of, record_logs
from test_research_repository import account  # noqa: F401 - fixture
from test_tavily_search_service import API_KEY, _Tavily

from app import advanced_research, main as main_module, maf_workflow
from app.maf import orchestrator as orchestrator_module
from app.maf.orchestrator import OrchestrationError
from app.services import research_runtime as runtime_module
from app.services import tavily_search_service as tavily_module
from app.services.research_runtime import ResearchConfigError, ResearchModelError
from app.services.tavily_search_service import TavilySearchService

EXECUTION_ID = "exec-1"
TOPIC = "Market structure of grid-scale storage"
DOC_TEXT = "Grid-scale storage revenue grew 12% year over year according to the uploaded report."
DOC_FILENAME = "storage-report.txt"
PROVIDER_SENTINEL = "provider-payload-sentinel"

#: Neutral wording on purpose: ``assess_source_quality`` tiers by URL / title keywords, so a fixed report text keeps
#: the source-quality assertions about the *sources*. ~1.05k characters and NO sources section, so the app has to
#: add the real, source-linked list itself.
REPORT = "# Storage report\n\n" + "Storage revenue grew over the period covered by the supplied sources [1]. " * 14

#: A long reply that brings its own sources heading (used where a layer compares reply length to the draft length).
LONG_REPORT = REPORT * 4 + "\n\n## Sources\n\n[1] Cited by the model\n    https://cited.example.com/page"

GAP_REPLY = (
    "PRIORITY_GAPS:\n- x\n\nRECOMMENDED_QUERIES:\n- gap query A\n- gap query B\n\nSOURCE_QUALITY_NEEDS:\n- peer reviewed"
)

DEFAULT_REPLIES: Dict[str, Any] = {
    "planner": _PLAN_REPLY,
    "queries": '["double query one", "double query two"]',
    "synthesis": "Finding grounded in the supplied context [1].",
    "writer": REPORT,
    "editor": REPORT,
    "reviser": REPORT,
    "summarizer": "Executive summary of the findings.",
    "gap": GAP_REPLY,
    "critic": "Critique: tighten the argument.",
    "strategist": "Plan: add detail to the claims.",
    "technical": "Technical perspective notes.",
    "business": "Business perspective notes.",
    "critical": "Critical perspective notes.",
    "claims": "Claim one: revenue grew 12%.\nClaim two: capacity doubled.",
    "verification": "Verification assessment of the claims.",
}

#: Persona text (lower-cased) -> script key. Order matters: the reviser persona also says "expert research writer".
ROUTES: Tuple[Tuple[str, str], ...] = (
    ("revising drafts", "reviser"),
    ("research critic", "critic"),
    ("improvement strategist", "strategist"),
    ("knowledge gaps", "gap"),
    ("senior technical expert", "technical"),
    ("strategic business analyst", "business"),
    ("critical reviewer", "critical"),
    ("extracting verifiable claims", "claims"),
    ("assessing claim verification", "verification"),
    ("research planner", "planner"),
    ("query generator", "queries"),
    ("expert researcher", "synthesis"),
    ("expert research writer", "writer"),
    ("research editor", "editor"),
    ("executive summaries", "summarizer"),
)

#: The first aspects of the research configuration, in order: (key, the title used in the fallback query).
ASPECTS = (
    ("core_concepts", "Core concepts and fundamental definitions"),
    ("current_state", "Current state and recent developments"),
)


class Script:
    """The persona-routed chat model double. Reply values: a string, an exception (raised), or ``(text, i) -> either``."""

    def __init__(self, **overrides: Any) -> None:
        self.replies: Dict[str, Any] = {**DEFAULT_REPLIES, **overrides}
        self.calls: List[Tuple[str, str]] = []

    def __call__(self, messages: Any, options: Any) -> str:
        persona = persona_of(messages, options)
        key = next((route for needle, route in ROUTES if needle in persona), "unscripted")
        index = sum(1 for earlier, _ in self.calls if earlier == key)
        user_text = _user_text(messages)
        self.calls.append((key, user_text))
        reply = self.replies.get(key, "unscripted persona reply")
        if callable(reply):
            reply = reply(user_text, index)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def keys(self) -> List[str]:
        return [key for key, _ in self.calls]

    def of(self, key: str) -> List[str]:
        return [text for call_key, text in self.calls if call_key == key]

    def count(self, key: str) -> int:
        return len(self.of(key))


def watch(snapshots: Dict[Tuple[str, int], Tuple[Any, Any]], key: str, reply: Any, *, call: int = 0) -> Callable:
    """A reply that records ``(current_task, progress)`` of the running execution when call number ``call`` arrives."""

    def wrapped(_user_text: str, index: int) -> Any:
        if index == call:
            state = main_module.active_executions[EXECUTION_ID]
            snapshots[(key, index)] = (state["current_task"], state["progress"])
        return reply

    return wrapped


def web_tavily(fail_when: Optional[Callable[[dict, int], bool]] = None) -> Tuple[TavilySearchService, _Tavily]:
    """A REAL ``TavilySearchService`` over ``MockTransport``: every call returns one shared and one unique result.

    ``fail_when(body, n)`` (``n`` counts every request from 1) makes a request answer HTTP 500.
    """
    counter = itertools.count(1)

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        n = next(counter)
        if fail_when is not None and fail_when(body, n):
            return httpx.Response(500, json={"detail": "upstream failure"})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Shared overview",
                        "url": "https://shared.example.com/overview",
                        "content": "Shared page text.",
                    },
                    {
                        "title": f"Overview {n}",
                        "url": f"https://unique{n}.example.net/page",
                        "content": f"Unique page text {n}.",
                    },
                ],
                "images": [],
            },
        )

    tavily = _Tavily(answer)
    service = TavilySearchService(api_key=API_KEY, web_fallback_enabled=True, transport=tavily.transport)
    return service, tavily


class Pipeline:
    """One wired app (every service over the doubles) plus the script and the ``runtime.ask`` spy."""

    def __init__(self, wiring: Any, script: Script, asks: List[Dict[str, Any]]) -> None:
        self.wiring = wiring
        self.script = script
        self.asks = asks

    async def documents(self, *, text: str = DOC_TEXT, filename: str = DOC_FILENAME) -> Dict[str, Any]:
        """Upload a real document through the app's own services and select it the way ``/start`` does."""
        await store_document(self.wiring, file_id="doc-1", text=text, filename=filename)
        context = await main_module.prepare_document_context(["doc-1"], DEV_USER_ID)
        assert context is not None and context["documents_loaded"] == 1
        return context

    async def run(
        self,
        depth: str = "quick",
        *,
        topic: str = TOPIC,
        max_sources: int = 5,
        context: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        execution_id: str = EXECUTION_ID,
    ) -> Dict[str, Any]:
        put_execution(execution_id)
        await main_module.setup_research_agents(self.wiring.registry, self.wiring.runtime)
        return await main_module.execute_research_programmatically(
            self.wiring.registry,
            self.wiring.orchestrator,
            execution_id,
            topic,
            depth,
            max_sources,
            True,
            context,
            model,
        )


@pytest.fixture
def pipeline(monkeypatch, account):  # noqa: F811 - fixture shadowing is how pytest resolves it
    def make(reply: Any = None, tavily: Optional[TavilySearchService] = None) -> Pipeline:
        script = reply if isinstance(reply, Script) else Script(**(reply or {}))
        wiring = wire(monkeypatch, account, reply=script, tavily=tavily, replace_tasks=False)
        asks: List[Dict[str, Any]] = []
        original = wiring.runtime.ask

        async def spy(role: Any, **kwargs: Any) -> str:
            asks.append({"role": role, **kwargs})
            return await original(role, **kwargs)

        monkeypatch.setattr(wiring.runtime, "ask", spy)
        return Pipeline(wiring, script, asks)

    return make


def final_state() -> Dict[str, Any]:
    return main_module.active_executions[EXECUTION_ID]


def all_logs(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Record every module logger the pipeline writes to (a failed assertion never echoes their content)."""
    modules = (main_module, advanced_research, orchestrator_module, maf_workflow, runtime_module, tavily_module)
    return [record_logs(monkeypatch, module) for module in modules]


def logs_text(recorders: List[Any]) -> str:
    return "\n".join(recorder.text() for recorder in recorders)


# ============================================================================
# Guards: nothing is asked of the model without evidence or without a runtime
# ============================================================================


@pytest.mark.asyncio
async def test_without_documents_or_web_search_it_fails_before_any_model_call(pipeline) -> None:
    p = pipeline()
    with pytest.raises(maf_workflow.ResearchEvidenceError) as caught:
        await p.run("quick")

    message = str(caught.value)
    assert "upload documents" in message
    assert p.wiring.tavily.unavailable_reason in message
    assert p.script.calls == []
    assert p.wiring.model.calls == []


@pytest.mark.asyncio
async def test_without_a_model_runtime_it_reports_a_configuration_error(pipeline, monkeypatch) -> None:
    p = pipeline()
    context = await p.documents()
    monkeypatch.setattr(main_module, "research_runtime", None)

    with pytest.raises(ResearchConfigError, match="not initialised"):
        await p.run("quick", context=context)
    assert p.script.calls == []


@pytest.mark.asyncio
async def test_when_every_web_search_fails_no_report_is_written(pipeline) -> None:
    service, tavily = web_tavily(fail_when=lambda body, n: True)
    p = pipeline(tavily=service)

    with pytest.raises(maf_workflow.ResearchEvidenceError, match="No research findings"):
        await p.run("quick")

    assert len(tavily.requests) == 2  # one query per aspect at quick depth - nothing was retried or invented
    assert p.script.count("synthesis") == 0
    assert p.script.count("writer") == 0


# ============================================================================
# Documents only (the real upload -> research -> cited report use case, without the web fallback)
# ============================================================================


@pytest.mark.asyncio
async def test_a_documents_only_quick_run_is_grounded_and_source_linked(pipeline) -> None:
    snapshots: Dict[Tuple[str, int], Tuple[Any, Any]] = {}
    p = pipeline(
        {
            "planner": watch(snapshots, "planner", _PLAN_REPLY),
            "synthesis": watch(snapshots, "synthesis", DEFAULT_REPLIES["synthesis"]),
            "writer": watch(snapshots, "writer", REPORT),
        }
    )
    context = await p.documents()

    results = await p.run("quick", context=context)

    # One planner call, one synthesis per aspect (no web search -> no query-generation model call), then the writer,
    # the editor and the summarizer. Nothing unscripted was ever asked.
    assert p.script.keys() == ["planner", "synthesis", "synthesis", "writer", "editor", "summarizer"]
    assert _PLAN_REPLY.strip() in results["research_plan"]
    assert "Finding grounded" in results["core_concepts"]
    assert "Finding grounded" in results["current_state"]
    assert "research_warnings" not in results

    # The uploaded document text and the explicit "no web" marker are what the model was given.
    for prompt in p.script.of("synthesis"):
        assert DOC_TEXT in prompt
        assert main_module._NO_WEB_CONTEXT in prompt
        assert "## Uploaded Research Documents" in prompt

    # The report ends with the real, linked source list although the model wrote none.
    assert results["final_report"].rstrip().endswith("## Sources\n\n[1] storage-report.txt\n    doc-1")
    assert REPORT.strip() in results["final_report"]
    assert results["executive_summary"] == "Executive summary of the findings."
    assert results["sources_count"] == 1
    assert results["sources"] == [
        {"title": DOC_FILENAME, "url": "doc-1", "source_type": "document", "content": ""}
    ]
    assert results["total_document_sources"] == 1
    assert results["document_sources"][0]["file_id"] == "doc-1"

    # Progress was published phase by phase and the run ended finished.
    assert snapshots[("planner", 0)] == ("Phase 1: Research Planning (quick mode)", 10.0)
    assert snapshots[("synthesis", 0)] == ("Phase 2: Concurrent Investigation", 35.0)
    assert snapshots[("writer", 0)] == ("Phase 3: Synthesizing Findings", 50.0)
    state = final_state()
    assert state["progress"] == 100.0
    assert state["current_task"] is None
    assert state["completed_tasks"] == [
        "Phase 1: Research Planning (sequential)",
        "Phase 2: Multi-Query Deep Research (0 unique sources)",
        "Phase 3-6: Synthesis, Validation, Finalization, Summarization (sequential)",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, role",
    [(None, ModelRole.FAST), ("gpt-5.6-sol", ModelRole.SYNTHESIZER), ("gpt-5.4", ModelRole.SPECIALIST)],
)
async def test_the_selected_deployment_decides_the_synthesis_role(pipeline, model, role) -> None:
    p = pipeline()
    context = await p.documents()

    await p.run("quick", context=context, model=model)

    synthesis = [ask for ask in p.asks if ask["name"] == "Research Synthesizer"]
    assert [ask["role"] for ask in synthesis] == [role, role]
    # Every call goes through the shared runtime: the purpose names the step, never the content.
    assert {ask["purpose"] for ask in synthesis} == {"Synthesize research findings"}


# ============================================================================
# Failures are honest and content-free
# ============================================================================


@pytest.mark.asyncio
async def test_when_every_synthesis_fails_nothing_is_written_and_nothing_leaks(pipeline, monkeypatch) -> None:
    p = pipeline({"synthesis": RuntimeError(PROVIDER_SENTINEL)})
    context = await p.documents()
    recorders = all_logs(monkeypatch)

    with pytest.raises(maf_workflow.ResearchEvidenceError, match="No research findings"):
        await p.run("quick", context=context)

    assert p.script.count("writer") == 0
    text = logs_text(recorders)
    assert PROVIDER_SENTINEL not in text and TOPIC not in text and DOC_TEXT not in text
    failures = [fields for _, event, fields in recorders[0].records if event == "Code-based execution failed"]
    assert failures == [{"error_type": "ResearchEvidenceError"}]


@pytest.mark.asyncio
async def test_one_failed_query_is_a_warning_and_the_run_continues(pipeline, monkeypatch) -> None:
    first_fails = lambda user_text, index: (  # noqa: E731
        RuntimeError(PROVIDER_SENTINEL) if index == 0 else DEFAULT_REPLIES["synthesis"]
    )
    p = pipeline({"synthesis": first_fails})
    context = await p.documents()
    recorders = all_logs(monkeypatch)

    results = await p.run("quick", context=context)

    warnings = results["research_warnings"]
    assert len(warnings) == 1
    failed_aspect = warnings[0].split(":")[0]
    assert failed_aspect in {key for key, _ in ASPECTS}
    assert warnings[0] == f"{failed_aspect}: query 1 failed (ResearchModelError)"
    assert results[failed_aspect] == ""
    other = next(key for key, _ in ASPECTS if key != failed_aspect)
    assert "Finding grounded" in results[other]
    # The run still produced a report from the aspect that did work, with no pseudo-finding for the failed one.
    assert results["final_report"]
    assert "Error:" not in json.dumps(results, default=str)
    text = logs_text(recorders) + json.dumps(results, default=str)
    assert PROVIDER_SENTINEL not in text and TOPIC not in logs_text(recorders)


@pytest.mark.asyncio
async def test_a_blank_writer_and_editor_reply_is_a_failed_run_not_an_empty_report(pipeline) -> None:
    p = pipeline({"writer": "", "editor": ""})
    context = await p.documents()

    with pytest.raises(ResearchModelError, match="no report"):
        await p.run("quick", context=context)


@pytest.mark.asyncio
async def test_a_blank_editor_reply_falls_back_to_the_writers_draft(pipeline) -> None:
    p = pipeline({"editor": ""})
    context = await p.documents()

    results = await p.run("quick", context=context)

    assert REPORT.strip() in results["draft_report"]
    assert REPORT.strip() in results["final_report"]
    assert "## Sources" in results["final_report"]
    assert results["executive_summary"] == "Executive summary of the findings."


@pytest.mark.asyncio
async def test_a_blank_writer_reply_does_not_shift_the_other_roles(pipeline) -> None:
    # The pipeline used to read the three outputs by position: dropping the writer's blank reply turned the editor's
    # report into the "draft" and the summary into the "final report". Outputs are now matched by agent.
    editor_text = "# Edited report\n\n" + "Edited storage text that is grounded in the sources [1]. " * 12
    p = pipeline({"writer": "", "editor": editor_text})
    context = await p.documents()

    results = await p.run("quick", context=context)

    assert "draft_report" not in results
    assert editor_text.strip() in results["final_report"]
    assert results["final_report"].rstrip().endswith("[1] storage-report.txt\n    doc-1")
    assert results["executive_summary"] == "Executive summary of the findings."
    assert results["executive_summary"] not in results["final_report"]


@pytest.mark.asyncio
async def test_a_provider_failure_in_the_writer_is_content_free(pipeline, monkeypatch) -> None:
    p = pipeline({"writer": RuntimeError(PROVIDER_SENTINEL)})
    context = await p.documents()
    recorders = all_logs(monkeypatch)

    with pytest.raises(OrchestrationError) as caught:
        await p.run("quick", context=context)

    assert "RuntimeError" in str(caught.value)
    assert PROVIDER_SENTINEL not in str(caught.value)
    assert PROVIDER_SENTINEL not in logs_text(recorders)
    assert main_module._safe_error_text(caught.value) == str(caught.value)


# ============================================================================
# Web fallback (real TavilySearchService over a mock transport)
# ============================================================================


@pytest.mark.asyncio
async def test_a_web_quick_run_searches_and_cites_the_retrieved_sources(pipeline, monkeypatch) -> None:
    service, tavily = web_tavily()
    p = pipeline(tavily=service)
    recorders = all_logs(monkeypatch)

    results = await p.run("quick")

    # One query-generation call and one search per aspect; the search carries the model's query and the key.
    assert p.script.count("queries") == 2
    assert len(tavily.requests) == 2
    for request in tavily.requests:
        body = json.loads(request.content)
        assert body["query"] == "double query one" and body["max_results"] == 5
        assert request.headers["authorization"] == f"Bearer {API_KEY}"

    # Three distinct pages (the shared page is retrieved twice and listed once), all web sources.
    titles = {source["title"] for source in results["sources"]}
    assert titles == {"Shared overview", "Overview 1", "Overview 2"}
    assert {source["source_type"] for source in results["sources"]} == {"web"}
    assert results["sources_count"] == 3
    assert results["source_quality"] == {
        "tier_1_count": 0,
        "tier_2_count": 0,
        "tier_3_count": 0,
        "tier_4_count": 3,
        "average_quality_score": 0.5,
    }

    # The model wrote no sources section, so the app appended the retrieved list.
    report = results["final_report"]
    assert "## Sources" in report
    assert "[1] Shared overview\n    https://shared.example.com/overview" in report
    assert "https://unique1.example.net/page" in report and "https://unique2.example.net/page" in report
    assert final_state()["completed_tasks"][1] == "Phase 2: Multi-Query Deep Research (3 unique sources)"

    # No key (or query text) in what was returned or logged.
    assert API_KEY not in json.dumps(results, default=str)
    text = logs_text(recorders)
    assert API_KEY not in text and "double query one" not in text and TOPIC not in text


@pytest.mark.asyncio
async def test_a_failed_search_is_a_content_free_warning(pipeline, monkeypatch) -> None:
    service, tavily = web_tavily(fail_when=lambda body, n: n == 1)
    p = pipeline(tavily=service)
    recorders = all_logs(monkeypatch)

    results = await p.run("quick")

    assert len(tavily.requests) == 2
    warnings = results["research_warnings"]
    assert len(warnings) == 1
    failed_aspect = warnings[0].split(":")[0]
    assert warnings[0] == f"{failed_aspect}: query 1 failed (TavilySearchError)"
    assert p.script.count("synthesis") == 1  # the failed aspect never reached the model
    assert results["final_report"]
    text = logs_text(recorders)
    assert "upstream failure" not in text and "double query one" not in text


@pytest.mark.asyncio
async def test_unparseable_query_generation_falls_back_to_the_topic_and_aspect(pipeline) -> None:
    service, tavily = web_tavily()
    p = pipeline({"queries": "not json"}, tavily=service)

    await p.run("quick")

    queries = {json.loads(request.content)["query"] for request in tavily.requests}
    assert queries == {f"{TOPIC} {title}" for _, title in ASPECTS}


# ============================================================================
# Comprehensive: self-refinement, validation and the multi-pass editor
# ============================================================================


@pytest.mark.asyncio
async def test_a_comprehensive_run_self_refines_validates_and_keeps_its_sources(pipeline) -> None:
    snapshots: Dict[Tuple[str, int], Tuple[Any, Any]] = {}
    p = pipeline(
        {
            "critic": watch(snapshots, "critic", DEFAULT_REPLIES["critic"]),
            "editor": watch(snapshots, "editor", REPORT, call=1),
        }
    )
    context = await p.documents()

    results = await p.run("comprehensive", context=context, max_sources=20)

    assert "unscripted" not in p.script.keys()
    assert p.script.count("synthesis") == 5  # five aspects, one fallback query each (no web search)
    assert p.script.count("critic") == p.script.count("strategist") == p.script.count("reviser") == 1
    refinement = results["refinement_1"]
    assert set(refinement) == {"critique", "improvements", "revised_length"}
    assert refinement["revised_length"] in (len(REPORT), len(REPORT.strip()))

    # The quality validator ran on the report and its sources; a short report cannot pass a comprehensive bar.
    validation = results["validation"]
    assert {"passed", "score", "issues", "warnings", "metrics"} <= set(validation)
    assert validation["passed"] is False
    assert p.script.count("editor") == 4  # the editor pass, then three validation-driven refinement passes
    assert validation["refinement_passes"] == 3

    # Comprehensive depth has neither the multi-perspective nor the fact-check layer.
    assert "multi_perspective_analysis" not in results and "fact_check" not in results
    assert "## Sources" in results["final_report"]
    assert results["final_report"].rstrip().endswith("[1] storage-report.txt\n    doc-1")

    task, progress = snapshots[("critic", 0)]
    assert task == "Self-Refinement 1/1" and 90.0 <= progress <= 95.0
    assert snapshots[("editor", 1)][0] == "Refinement Pass 1/3"
    assert final_state()["progress"] == 100.0


@pytest.mark.asyncio
async def test_a_too_short_revision_is_rejected(pipeline, monkeypatch) -> None:
    p = pipeline({"reviser": "tiny"})
    context = await p.documents()
    recorders = all_logs(monkeypatch)

    results = await p.run("comprehensive", context=context, max_sources=20)

    assert p.script.count("reviser") == 1
    assert "refinement_1" not in results
    assert any("Revision rejected" in event for _, event, _ in recorders[0].records)
    assert REPORT.strip() in results["final_report"]


# ============================================================================
# Exhaustive: gap analysis with extra searches, perspectives and the fact-check layer
# ============================================================================


@pytest.mark.asyncio
async def test_an_exhaustive_run_adds_gap_searches_perspectives_and_fact_checking(pipeline) -> None:
    service, tavily = web_tavily()
    p = pipeline({"writer": LONG_REPORT, "editor": LONG_REPORT, "reviser": LONG_REPORT}, tavily=service)
    context = await p.documents()

    results = await p.run("exhaustive", context=context, max_sources=50)

    assert "unscripted" not in p.script.keys()
    assert p.script.count("queries") == 5 and p.script.count("synthesis") == 10
    assert p.script.count("gap") == 4
    assert p.script.count("critic") == p.script.count("strategist") == p.script.count("reviser") == 3

    # Document and web evidence are both in front of the model, with chain-of-thought synthesis at this depth.
    for prompt in p.script.of("synthesis"):
        assert "## Uploaded Research Documents" in prompt and "## Web Search Results" in prompt
        assert DOC_TEXT in prompt and "step-by-step" in prompt

    # 10 first-round searches, then 4 gap iterations of 2 recommended queries each, with the smaller result budget.
    bodies = [json.loads(request.content) for request in tavily.requests]
    assert len(bodies) == 18
    assert all(body["max_results"] == 5 for body in bodies[:10])
    assert {body["query"] for body in bodies[:10]} == {"double query one", "double query two"}
    gap_bodies = bodies[10:]
    assert all(body["max_results"] == 3 for body in gap_bodies)
    assert sorted(body["query"] for body in gap_bodies) == ["gap query A"] * 4 + ["gap query B"] * 4

    assert len(results["refinement_iterations"]) == 4
    assert results["total_iterations"] == 5
    assert all({"iteration", "gap_analysis", "source_quality"} <= set(row) for row in results["refinement_iterations"])

    # 1 shared + 18 unique pages + the uploaded document.
    assert results["sources_count"] == 20
    assert len({source["url"] for source in results["sources"]}) == 20
    assert [source["source_type"] for source in results["sources"]].count("document") == 1
    assert results["source_quality"]["tier_4_count"] == 19
    assert results["source_quality"]["average_quality_score"] == 0.5

    assert {"technical_expert", "business_analyst", "critical_reviewer"} <= set(results["multi_perspective_analysis"])
    assert {"extracted_claims", "verification_results", "sources_analyzed"} <= set(results["fact_check"])
    assert all(f"refinement_{n}" in results for n in (1, 2, 3))
    assert {"passed", "score", "issues", "warnings", "metrics"} <= set(results["validation"])

    completed = final_state()["completed_tasks"]
    assert "Multi-pass Refinement (4 iterations)" in completed
    assert "Multi-Perspective Analysis (Technical/Business/Critical)" in completed
    assert "Fact-Checking Layer" in completed
    assert final_state()["progress"] == 100.0


# ============================================================================
# The advanced-analysis helpers on their own
# ============================================================================


@pytest.mark.asyncio
async def test_gap_analysis_tiers_the_sources_and_bounds_the_prompt(pipeline) -> None:
    p = pipeline()
    sources = [
        {"title": "Shared overview", "url": "https://a.example.com/x"},
        {"title": "Overview 2", "url": "https://uni.edu/paper"},
        {"title": "Overview 3", "url": "https://stats.gov/data"},
        {"title": "Overview 4", "url": "https://www.reuters.com/markets"},
    ]

    result = await advanced_research.analyze_research_gaps(
        topic=TOPIC,
        iteration=2,
        previous_findings="x" * 5000,
        previous_sources=sources,
        runtime=p.wiring.runtime,
        model="gpt-5.4",
    )

    assert result["iteration"] == 2
    assert result["source_quality"] == {"tier_1": 1, "tier_2": 1, "tier_3": 1, "tier_4": 1}
    assert result["total_sources"] == 4
    assert "RECOMMENDED_QUERIES:" in result["gap_analysis"]

    (prompt,) = p.script.of("gap")
    assert "Iteration: 2/5" in prompt and "Tier 1 (Peer-reviewed): 1" in prompt
    assert "x" * 3000 in prompt and "x" * 3001 not in prompt  # the findings excerpt is bounded
    assert "#" not in prompt  # no stray code comment in the prompt text
    (ask,) = p.asks
    assert ask["name"] == "gap-analyst" and ask["purpose"] == "gap analysis"
    assert ask["role"] == ModelRole.SPECIALIST and ask["temperature"] == 0.3


@pytest.mark.asyncio
async def test_multi_perspective_analysis_asks_three_bounded_reviewers(pipeline) -> None:
    p = pipeline()

    result = await advanced_research.multi_perspective_analysis("R" * 6000, p.wiring.runtime, None)

    assert set(result) == {"technical_expert", "business_analyst", "critical_reviewer"}
    assert [ask["name"] for ask in p.asks] == [
        "perspective-technical-expert",
        "perspective-business-analyst",
        "perspective-critical-reviewer",
    ]
    assert {ask["role"] for ask in p.asks} == {ModelRole.SPECIALIST}  # no deployment -> the workhorse role
    assert {ask["temperature"] for ask in p.asks} == {0.4}
    for key in ("technical", "business", "critical"):
        (prompt,) = p.script.of(key)
        assert "R" * 4000 in prompt and "R" * 4001 not in prompt
    assert "Technical perspective notes." in str(result["technical_expert"])


@pytest.mark.asyncio
async def test_fact_check_extracts_claims_then_verifies_them_against_source_counts(pipeline) -> None:
    p = pipeline()
    sources = [
        {"title": "Overview 1", "url": "https://uni.edu/a"},
        {"title": "Overview 2", "url": "https://b.example.com/x"},
        {"title": "Overview 3", "url": "https://c.example.net/y"},
    ]

    result = await advanced_research.fact_check_claims("R" * 5000, sources, p.wiring.runtime, "gpt-5.4")

    assert set(result) == {"extracted_claims", "verification_results", "sources_analyzed"}
    assert result["sources_analyzed"] == 3
    assert [ask["name"] for ask in p.asks] == ["claim-extractor", "claim-verifier"]
    assert {ask["temperature"] for ask in p.asks} == {0.2}
    (extraction,) = p.script.of("claims")
    assert "R" * 3000 in extraction and "R" * 3001 not in extraction
    (verification,) = p.script.of("verification")
    assert "Original Source Count: 3" in verification
    assert "Source Quality: 1 academic, 2 other" in verification
    assert "Claim one: revenue grew 12%." in verification  # the extracted claims are what gets verified


# ============================================================================
# Telemetry: content-free logs (no topic, document text, filename, query text or key)
# ============================================================================


@pytest.mark.asyncio
async def test_logs_never_carry_the_topic_the_document_text_or_the_filename(pipeline, monkeypatch) -> None:
    topic = "topic-sentinel-quartz-7741"
    text = "document-text-sentinel-basalt-5520 grid storage finding."
    filename = "filename-sentinel-granite-3308.txt"
    p = pipeline()
    context = await p.documents(text=text, filename=filename)
    recorders = all_logs(monkeypatch)

    results = await p.run("quick", topic=topic, context=context)

    assert results["sources"][0]["title"] == filename  # the report cites the file the user chose ...
    logged = logs_text(recorders)
    for sentinel in (topic, "document-text-sentinel-basalt-5520", filename):  # ... but no log line carries it
        assert sentinel not in logged
    assert recorders[0].records, "the pipeline logged nothing, so the check above proves nothing"


@pytest.mark.asyncio
async def test_a_failed_gap_search_is_logged_by_type_and_length_only(pipeline, monkeypatch) -> None:
    gap_sentinel = "gap-sentinel-query-9931"
    gap_reply = (
        f"PRIORITY_GAPS:\n- x\n\nRECOMMENDED_QUERIES:\n- {gap_sentinel}\n\nSOURCE_QUALITY_NEEDS:\n- peer reviewed"
    )
    service, tavily = web_tavily(fail_when=lambda body, n: gap_sentinel in body["query"])
    p = pipeline({"gap": gap_reply, "writer": LONG_REPORT, "editor": LONG_REPORT, "reviser": LONG_REPORT}, tavily=service)
    recorders = all_logs(monkeypatch)

    results = await p.run("exhaustive", max_sources=50)

    gap_requests = [r for r in tavily.requests if gap_sentinel in json.loads(r.content)["query"]]
    assert len(gap_requests) == 4  # one failing gap search per iteration; the run still completed
    assert len(results["refinement_iterations"]) == 4
    failures = [fields for _, event, fields in recorders[0].records if event == "Gap search failed"]
    assert failures == [{"query_chars": len(gap_sentinel), "error_type": "TavilySearchError"}] * 4
    logged = logs_text(recorders)
    assert gap_sentinel not in logged and API_KEY not in logged and "upstream failure" not in logged
