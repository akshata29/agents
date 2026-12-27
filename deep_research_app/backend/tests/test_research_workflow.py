"""GA research workflow (planner -> researchers -> synthesizer -> reviewer -> summarizer).

UNIT-TEST DOUBLES: the chat client is a local function behind the real GA ``Agent`` / ``WorkflowBuilder`` /
``ResearchRuntime``; Tavily runs against ``httpx.MockTransport``. These tests prove graph wiring, fan-in/out,
event handling, error surfacing and source handling - not model quality and not provider connectivity.
"""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import make_fake_chat_client, make_runtime, persona_of, scripted_reply

from app import maf_workflow
from app.maf_workflow import (
    ensure_sources_section,
    execute_maf_workflow_research,
    parse_research_areas,
)
from app.models.file_models import DocumentSource
from app.services.tavily_search_service import TavilySearchService

DOC_SOURCES = [{"file_id": "file-1", "title": "Uploaded Document", "source_type": "document", "filename": "a.pdf"}]
DOC_CONTEXT = "The uploaded document says the segment grew steadily."


def _executors(result: dict, event_type: str) -> list:
    return [e["executor_id"] for e in result["events"] if e["type"] == event_type]


@pytest.mark.asyncio
async def test_documents_only_run_completes_through_all_five_executors(runtime, fake_client):
    result = await execute_maf_workflow_research(
        "A topic",
        "exec-1",
        runtime,
        tavily_service=None,
        document_context=DOC_CONTEXT,
        document_sources=DOC_SOURCES,
    )

    assert result["status"] == "completed", result.get("error")
    assert result["workflow_type"] == "maf-workflow"
    assert "edited" in result["final_report"]
    assert result["executive_summary"] == "Executive summary of the findings."
    assert result["metadata"]["workflow_type"] == "maf-workflow"
    # Source-linked: only the real uploaded document, exposed without its content.
    assert result["sources"] == [{"title": "Uploaded Document", "url": "file-1", "source_type": "document"}]
    assert "## Sources" in result["final_report"]
    completed = set(_executors(result, "executor_completed"))
    assert {"planner", "researcher_0", "researcher_1", "researcher_2", "synthesizer", "reviewer", "summarizer"} <= completed
    # Every model call went through the injected GA chat client (no other client was constructed).
    assert fake_client.calls


@pytest.mark.asyncio
async def test_raw_document_source_models_from_the_document_service_are_accepted(runtime, fake_client):
    """``DocumentResearchService`` hands the graph ``DocumentSource`` models, not dicts; both must work."""
    excerpt = "EXCERPT-MUST-NOT-BE-EXPOSED-IN-THE-PUBLIC-SOURCE-LIST"
    result = await execute_maf_workflow_research(
        "A topic",
        "exec-raw-sources",
        runtime,
        tavily_service=None,
        document_context=DOC_CONTEXT,
        document_sources=[DocumentSource(file_id="file-9", filename="notes.pdf", content_excerpt=excerpt)],
    )

    assert result["status"] == "completed", result.get("error")
    assert result["sources"] == [{"title": "notes.pdf", "url": "file-9", "source_type": "document"}]
    assert excerpt not in json.dumps(result["sources"])
    assert "## Sources" in result["final_report"]
    assert fake_client.calls


@pytest.mark.asyncio
async def test_fewer_planned_areas_than_researchers_still_completes():
    """The fan-in waits for every researcher, so an unassigned researcher sends a ``skipped`` marker."""

    def two_areas(messages, options):
        if "research planner" in persona_of(messages, options):
            return "RESEARCH AREAS:\n1. First area: why\n2. Second area: why\n"
        return scripted_reply(messages, options)

    client = make_fake_chat_client(two_areas)
    result = await execute_maf_workflow_research(
        "A topic",
        "exec-2",
        make_runtime(client=client),
        document_context=DOC_CONTEXT,
        document_sources=DOC_SOURCES,
    )
    assert result["status"] == "completed", result.get("error")
    assert "researcher_2" in _executors(result, "executor_completed")
    # Only the two planned areas were researched: 2 areas x 2 queries = 4 synthesis calls (not 6).
    synthesis_calls = [
        c for c in client.calls if "expert researcher" in persona_of(c["messages"], c["options"])
    ]
    assert len(synthesis_calls) == 4


@pytest.mark.asyncio
async def test_no_evidence_source_fails_fast_without_calling_the_model(runtime, fake_client):
    result = await execute_maf_workflow_research("A topic", "exec-3", runtime, tavily_service=None)
    assert result["status"] == "failed"
    assert "No evidence source" in result["error"]
    assert fake_client.calls == []  # nothing was asked of the model


@pytest.mark.asyncio
async def test_unconfigured_tavily_fails_fast_and_names_the_setting_not_a_value(runtime, fake_client):
    tavily = TavilySearchService(api_key=None, web_fallback_enabled=True)
    result = await execute_maf_workflow_research("A topic", "exec-4", runtime, tavily_service=tavily)
    assert result["status"] == "failed"
    assert "TAVILY_API_KEY" in result["error"]
    assert fake_client.calls == []


@pytest.mark.asyncio
async def test_model_failure_is_a_failed_run_not_a_canned_plan():
    def boom(messages, options):
        raise RuntimeError("provider exploded with secret-looking-detail")

    result = await execute_maf_workflow_research(
        "A topic", "exec-5", make_runtime(boom), document_context=DOC_CONTEXT, document_sources=DOC_SOURCES
    )
    assert result["status"] == "failed"
    assert "final_report" not in result
    # Only the type is surfaced - never the provider's message text.
    assert "secret-looking-detail" not in result["error"]
    assert "ResearchModelError" in result["error"]


@pytest.mark.asyncio
async def test_review_failure_keeps_the_real_report_and_records_a_warning():
    def reviewer_fails(messages, options):
        if "research editor" in persona_of(messages, options):
            raise RuntimeError("editor down")
        return scripted_reply(messages, options)

    result = await execute_maf_workflow_research(
        "A topic", "exec-6", make_runtime(reviewer_fails), document_context=DOC_CONTEXT, document_sources=DOC_SOURCES
    )
    assert result["status"] == "completed", result.get("error")
    assert "edited" not in result["final_report"]  # the unreviewed synthesized report was kept
    assert any("review step failed" in w for w in result["metadata"]["warnings"])


@pytest.mark.asyncio
async def test_dropped_sources_section_is_rebuilt_from_real_sources_only():
    def no_sources(messages, options):
        persona = persona_of(messages, options)
        if "research synthesizer" in persona:
            return "# Report\n\nBody text [1]."
        if "research editor" in persona:
            return "# Report (edited)\n\nBody text [1]."
        return scripted_reply(messages, options)

    result = await execute_maf_workflow_research(
        "A topic", "exec-7", make_runtime(no_sources), document_context=DOC_CONTEXT, document_sources=DOC_SOURCES
    )
    assert result["status"] == "completed", result.get("error")
    assert "## Sources" in result["final_report"]
    assert "[1] Uploaded Document" in result["final_report"]
    # The rebuilt section never contains the original filename or any retrieved content.
    assert "a.pdf" not in result["final_report"]
    assert any("rebuilt" in w for w in result["metadata"]["warnings"])


def test_ensure_sources_section_is_idempotent_and_never_invents():
    sources = [{"title": "T", "url": "https://example.test/x", "source_type": "web"}]
    rebuilt, appended = ensure_sources_section("Body", sources)
    assert appended and "[1] T" in rebuilt and "https://example.test/x" in rebuilt
    again, appended_again = ensure_sources_section(rebuilt, sources)
    assert not appended_again and again == rebuilt
    untouched, appended_none = ensure_sources_section("Body", [])
    assert not appended_none and untouched == "Body"


def test_parse_research_areas_handles_markdown_and_garbage():
    text = "RESEARCH AREAS:\n1. **Market size**: why\n2. `Risks`: why\nnot a list\n"
    assert parse_research_areas(text) == ["Market size", "Risks"]
    assert parse_research_areas("no numbered lines") == []


@pytest.mark.asyncio
async def test_progress_callback_failure_never_aborts_the_run(runtime):
    seen = []

    async def faulty(status: str, executor_id: str) -> None:
        seen.append(executor_id)
        raise RuntimeError("callback broke")

    result = await execute_maf_workflow_research(
        "A topic",
        "exec-8",
        runtime,
        document_context=DOC_CONTEXT,
        document_sources=DOC_SOURCES,
        progress_callback=faulty,
    )
    assert result["status"] == "completed", result.get("error")
    assert "planner" in seen


@pytest.mark.asyncio
async def test_available_tavily_results_become_source_linked_citations(runtime):
    """UNIT-TEST DOUBLE for the Tavily HTTP service (``httpx.MockTransport``); no network is used."""
    requests: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "Web Result", "url": "https://example.test/page", "content": "Snippet text.", "raw_content": ""}
                ],
                "images": [],
            },
        )

    tavily = TavilySearchService(api_key="test-key", web_fallback_enabled=True, transport=httpx.MockTransport(handler))
    result = await execute_maf_workflow_research("A topic", "exec-9", runtime, tavily_service=tavily)
    assert result["status"] == "completed", result.get("error")
    assert requests, "the (mock) web search was never called"
    assert {"title": "Web Result", "url": "https://example.test/page", "source_type": "web"} in result["sources"]


@pytest.mark.asyncio
async def test_web_search_error_is_recorded_not_hidden(runtime):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    tavily = TavilySearchService(api_key="test-key", web_fallback_enabled=True, transport=httpx.MockTransport(handler))
    # Documents keep the run grounded; the failed searches are visible in the metadata.
    result = await execute_maf_workflow_research(
        "A topic", "exec-10", runtime, tavily_service=tavily, document_context=DOC_CONTEXT, document_sources=DOC_SOURCES
    )
    assert result["status"] == "completed", result.get("error")
    warnings = result["metadata"]["warnings"]
    assert any("web search failed" in w for w in warnings)
    assert all("boom" not in w for w in warnings)


@pytest.mark.asyncio
async def test_web_search_error_without_documents_fails_with_explicit_evidence_error(runtime):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    tavily = TavilySearchService(api_key="test-key", web_fallback_enabled=True, transport=httpx.MockTransport(handler))
    result = await execute_maf_workflow_research("A topic", "exec-11", runtime, tavily_service=tavily)
    assert result["status"] == "failed"
    assert "ResearchEvidenceError" in result["error"]


def test_workflow_module_builds_no_raw_provider_client():
    assert not hasattr(maf_workflow, "AzureOpenAI")
    assert not hasattr(maf_workflow, "TavilyClient")
