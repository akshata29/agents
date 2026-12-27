"""Background task functions of the app - UNIT-TEST DOUBLES (see ``app_harness``).

Real here: the task functions of ``app.main``, the GA workflow graph (for the end-to-end graph test), the real
repository / file handler / document service over the in-memory doubles. Doubles: Cosmos, Blob, the chat model and,
where a test needs to steer the outcome, the workflow / pipeline entry points (patched to return or raise a chosen
result). Nothing here is evidence about model quality, Azure services or a deployed app.
"""

# Pytest fixtures (task_env, account) are imported by name from the shared harness and re-declared as test
# parameters; that is the intended pytest idiom, so ruff's F811 is suppressed for this module.
# ruff: noqa: F811

from __future__ import annotations

import json
from typing import Any, Dict, List

import httpx
import pytest
from app_harness import DEV_USER_ID, put_execution, store_document
from app_harness import task_env  # noqa: F401 - fixture
from conftest import record_logs
from test_research_repository import STATE, account, run_doc  # noqa: F401

from app import main as main_module
from app import maf_workflow
from app.maf.orchestrator import OrchestrationError
from app.persistence import PersistenceUnavailableError
from app.services.research_runtime import ResearchConfigError, ResearchModelError
from app.services.tavily_search_service import TavilySearchError, TavilyUnavailableError

asyncio_test = pytest.mark.asyncio

DOC_TEXT = "Grid-scale storage revenue grew 12% year over year according to the uploaded report."
SENTINEL = "provider-payload-sentinel"  # inside a ``raw_response`` that must never be persisted or broadcast
EXECUTORS = ["planner", "researcher_0", "researcher_1", "researcher_2", "synthesizer", "reviewer", "summarizer"]


class Socket:
    """A WebSocket stand-in that records what the server sends it."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_json(self, payload: Dict[str, Any]) -> None:
        self.sent.append(payload)

    def types(self) -> List[str]:
        return [message["type"] for message in self.sent]


def profile_metadata(mode: str = "maf-workflow") -> Dict[str, Any]:
    """The metadata ``/api/research/start`` stores on an execution (the part persistence copies to the run)."""
    profile = main_module._execution_profile(mode)
    return {
        "topic": "Topic",
        "execution_mode": mode,
        "orchestration_pattern": profile["orchestration_pattern"],
        "framework": "Microsoft Agent Framework (GA)",
        "workflow_engine": profile["workflow_engine"],
    }


def seed_run(wiring, run_id: str = "run-1", session: str = "s-1", status: str = "running", **extra: Any) -> None:
    wiring.account.seed(STATE, run_doc(run_id, session=session, user=DEV_USER_ID, status=status, **extra))


def start_execution(execution_id: str = "exec-1", mode: str = "maf-workflow", **extra: Any) -> Dict[str, Any]:
    return put_execution(
        execution_id, run_id="run-1", session_id="s-1", metadata=profile_metadata(mode), **extra
    )


def document_context(text: str = DOC_TEXT) -> Dict[str, Any]:
    return {
        "document_context": text,
        "document_sources": [{"file_id": "doc-1", "filename": "storage-report.txt", "content_excerpt": text[:40]}],
        "document_stats": {"total_words": len(text.split()), "total_pages": 1},
    }


# --------------------------------------------------------------------------- _safe_error_text


@pytest.mark.parametrize(
    "exc",
    [
        ResearchConfigError("config text"),
        ResearchModelError("model text"),
        OrchestrationError("orchestration text"),
        TavilyUnavailableError("tavily unavailable text"),
        TavilySearchError("tavily search text"),
        maf_workflow.ResearchEvidenceError("evidence text"),
    ],
)
def test_content_free_errors_keep_their_message(exc):
    assert main_module._safe_error_text(exc) == str(exc)


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("private topic text"),
        RuntimeError("Bearer abc.def.ghi"),
        KeyError("secret-key"),
        httpx.ConnectError("https://example.invalid/search?q=private+query"),
    ],
)
def test_other_errors_are_reported_by_type_only(exc):
    text = main_module._safe_error_text(exc)
    assert text == f"Research failed ({type(exc).__name__})"
    for fragment in ("private", "Bearer", "secret", "example.invalid"):
        assert fragment not in text


# --------------------------------------------------------------------------- save_execution_to_cosmos


@asyncio_test
async def test_nothing_is_saved_without_a_persisted_run(task_env, monkeypatch):
    calls: List[Any] = []

    async def spy(run_id, updates):
        calls.append(run_id)

    monkeypatch.setattr(task_env.repository, "update_run", spy)
    put_execution("exec-1")  # no run_id / session_id: persistence was unavailable when it started
    await main_module.save_execution_to_cosmos("exec-1", "completed", {"final_report": "x"})
    await main_module.save_execution_to_cosmos("never-started", "completed", {"final_report": "x"})
    assert calls == []


@asyncio_test
async def test_nothing_is_saved_when_persistence_is_not_configured(task_env, monkeypatch):
    start_execution()
    monkeypatch.setattr(main_module, "repository", None)
    await main_module.save_execution_to_cosmos("exec-1", "completed", {"final_report": "x"})  # must not raise
    assert task_env.state_docs("research_run") == []


@asyncio_test
async def test_a_successful_result_is_persisted_in_canonical_sections(task_env):
    seed_run(task_env)
    start_execution(completed_tasks=["planner", "researcher_0"])
    report = "# Report\n\nBody [1].\n\n## Sources\n\n[1] A\n    https://a.example/page\n"
    results = {
        "final_report": report,
        "executive_summary": "Summary",
        "research_plan": "Plan",
        "sources": [{"title": "A", "url": "https://a.example/page", "source_type": "web"}],
        "sources_count": 1,
        "raw_response": {"leak": SENTINEL},
    }
    details = {"tasks": [{"task_number": 1, "name": "planner", "status": "completed"}], "execution_mode": "maf-workflow"}

    await main_module.save_execution_to_cosmos("exec-1", "completed", results, details)

    run = await task_env.repository.get_run("run-1")
    assert run.status == "completed" and run.progress == 100.0 and run.completed_at is not None
    assert run.research_report == report and run.summary == "Summary"
    assert run.sources_analyzed == 1
    assert run.completed_tasks == ["planner", "researcher_0"]
    assert run.execution_details == details
    profile = profile_metadata()
    assert run.orchestration_pattern == profile["orchestration_pattern"]
    assert run.framework == "Microsoft Agent Framework (GA)"
    assert run.workflow_engine == profile["workflow_engine"]
    assert run.result_sections["final_report"] == report
    assert run.task_results["sources"] == results["sources"]
    # Provider payloads are never persisted.
    assert SENTINEL not in json.dumps(run.model_dump(mode="json"), default=str)


@asyncio_test
async def test_sections_are_found_under_their_aliases_and_nested_results(task_env):
    seed_run(task_env)
    start_execution()
    results = {
        "result": {"report": "R", "summary": "S", "plan": "P", "references": [{"title": "c1", "url": "u1"}]},
        "sources_analyzed": "7",
    }
    await main_module.save_execution_to_cosmos("exec-1", "success", results)
    run = await task_env.repository.get_run("run-1")
    assert run.status == "completed"  # the code pipeline reports "success"
    assert (run.research_report, run.summary) == ("R", "S")
    assert run.citations == [{"title": "c1", "url": "u1"}]
    assert run.sources_analyzed == 7
    assert run.result_sections["research_plan"] == "P"


@asyncio_test
async def test_a_failed_status_keeps_the_progress_and_a_bounded_error(task_env):
    seed_run(task_env)
    start_execution(progress=35.0, error="x" * 600)
    await main_module.save_execution_to_cosmos("exec-1", "failed", {"error": "x"})
    run = await task_env.repository.get_run("run-1")
    assert run.status == "failed" and run.progress == 35.0
    assert run.error_message == "x" * 500


@asyncio_test
async def test_persistence_failures_never_fail_the_run_or_reach_the_log(task_env, monkeypatch):
    start_execution()
    logs = record_logs(monkeypatch, main_module)

    async def down(run_id, updates):
        raise PersistenceUnavailableError("cosmos account secret-host is down")

    monkeypatch.setattr(task_env.repository, "update_run", down)
    await main_module.save_execution_to_cosmos("exec-1", "completed", {"final_report": "x"})  # must not raise
    assert "secret-host" not in logs.text()
    assert any(level == "error" and fields.get("error_type") == "PersistenceUnavailableError"
               for level, _event, fields in logs.records)


# --------------------------------------------------------------------------- _record_failed_execution


@asyncio_test
async def test_failing_an_unknown_execution_is_a_no_op(task_env):
    await main_module._record_failed_execution("never-started", "boom", "maf-workflow")
    assert main_module.active_executions == {}


@asyncio_test
async def test_a_failed_execution_is_marked_persisted_and_sent_to_its_own_sockets_only(task_env):
    seed_run(task_env)
    start_execution(completed_tasks=["planner"])
    mine, other = Socket(), Socket()
    main_module.websocket_connections["exec-1"] = [mine]
    main_module.websocket_connections["exec-2"] = [other]

    await main_module._record_failed_execution("exec-1", "The research workflow produced no report", "maf-workflow")

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed" and info["current_task"] == "Failed"
    assert info["error"] == "The research workflow produced no report"
    assert info["end_time"] and info["duration"] >= 0
    assert mine.sent == [
        {"type": "error", "execution_id": "exec-1", "status": "failed",
         "error": "The research workflow produced no report"}
    ]
    assert other.sent == []

    run = await task_env.repository.get_run("run-1")
    assert run.status == "failed" and run.error_message == "The research workflow produced no report"
    tasks = run.execution_details["tasks"]
    assert [t["name"] for t in tasks] == ["planner", "workflow"]
    assert tasks[-1] == {
        "task_number": 2, "name": "workflow", "status": "failed", "agent": "maf-workflow",
        "output": "The research workflow produced no report",
    }
    assert run.execution_details["execution_mode"] == "maf-workflow"


# --------------------------------------------------------------------------- graph task


@asyncio_test
async def test_the_graph_task_runs_the_real_workflow_persists_and_broadcasts(task_env):
    await store_document(task_env, file_id="doc-1", text=DOC_TEXT, filename="storage-report.txt")
    context = await main_module.prepare_document_context(["doc-1"], DEV_USER_ID)
    assert context is not None and context["documents_loaded"] == 1
    seed_run(task_env)
    start_execution()
    mine, other = Socket(), Socket()
    main_module.websocket_connections["exec-1"] = [mine]
    main_module.websocket_connections["exec-2"] = [other]

    await main_module.execute_maf_workflow_research_task("exec-1", "Grid-scale storage", 5, context, None)

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "completed" and info["progress"] == 100.0 and info["current_task"] == "Completed"
    assert sorted(info["completed_tasks"]) == sorted(EXECUTORS)
    assert info["results"]["status"] == "completed" and info["results"]["final_report"].strip()
    assert info["result"] is info["results"]
    assert info["duration"] >= 0

    # One progress message per executor, then the completion; nothing reached another execution's socket.
    assert mine.types() == ["progress"] * 7 + ["complete"]
    assert mine.sent[-2]["progress"] == pytest.approx(90.0)
    complete = mine.sent[-1]
    assert complete["status"] == "completed" and complete["results"]["final_report"] == info["results"]["final_report"]
    assert other.sent == []

    run = await task_env.repository.get_run("run-1")
    assert run.status == "completed" and run.progress == 100.0
    assert run.research_report == info["results"]["final_report"]
    assert "## Sources" in run.research_report
    rows = run.execution_details["tasks"]
    assert sorted(row["name"] for row in rows) == sorted(EXECUTORS)
    assert all(row["status"] == "completed" for row in rows)
    assert run.execution_details["execution_mode"] == "maf-workflow"
    assert run.error_message is None


@asyncio_test
async def test_the_graph_task_passes_the_selection_and_the_document_context(task_env, monkeypatch):
    captured: Dict[str, Any] = {}

    async def workflow(**kwargs):
        captured.update(kwargs)
        return {"status": "completed", "final_report": "# R", "executive_summary": "S", "sources": []}

    monkeypatch.setattr(maf_workflow, "execute_maf_workflow_research", workflow)
    put_execution("exec-1")
    context = document_context()
    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 12, context, "gpt-5.4-mini")

    assert captured["topic"] == "Topic" and captured["execution_id"] == "exec-1"
    assert captured["model"] == "gpt-5.4-mini" and captured["max_sources"] == 12
    assert captured["queries_per_area"] == 2 and captured["results_per_query"] == 5
    assert captured["document_context"] == DOC_TEXT
    assert captured["document_sources"] == context["document_sources"]
    assert captured["runtime"] is task_env.runtime and captured["tavily_service"] is task_env.tavily
    assert main_module.active_executions["exec-1"]["status"] == "completed"


@asyncio_test
async def test_progress_is_reported_per_completed_executor(task_env, monkeypatch):
    seen: List[Dict[str, Any]] = []

    async def workflow(**kwargs):
        callback = kwargs["progress_callback"]
        info = main_module.active_executions["exec-1"]
        await callback("executor_completed", "planner")
        seen.append({"progress": info["progress"], "task": info["current_task"], "done": list(info["completed_tasks"])})
        await callback("executor_started", "researcher_0")  # not a completion: ignored
        await callback("executor_completed", "researcher_0")
        seen.append({"progress": info["progress"], "task": info["current_task"], "done": list(info["completed_tasks"])})
        main_module.active_executions.pop("exec-1")
        await callback("executor_completed", "synthesizer")  # the run vanished: ignored, no error
        return {"status": "completed", "final_report": "# R", "executive_summary": "S", "sources": []}

    monkeypatch.setattr(maf_workflow, "execute_maf_workflow_research", workflow)
    put_execution("exec-1")
    sock = Socket()
    main_module.websocket_connections["exec-1"] = [sock]

    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 5, None, None)

    assert seen[0] == {"progress": pytest.approx(10 + 80 / 7), "task": "Completed: planner", "done": ["planner"]}
    assert seen[1]["progress"] == pytest.approx(10 + 2 * 80 / 7)
    assert seen[1]["task"] == "Completed: researcher_0" and seen[1]["done"] == ["planner", "researcher_0"]
    assert [m["current_task"] for m in sock.sent if m["type"] == "progress"] == [
        "Completed: planner", "Completed: researcher_0",
    ]


@pytest.mark.parametrize(
    "result, expected",
    [
        ({"status": "no_output", "error": "Workflow completed but no final output received"},
         "Workflow completed but no final output received"),
        ({"status": "failed"}, "The research workflow produced no report"),
        ({"status": "failed", "error": "No evidence source is available for this research run: upload documents"},
         "No evidence source is available for this research run: upload documents"),
    ],
)
@asyncio_test
async def test_a_graph_result_that_is_not_completed_is_a_failed_run(task_env, monkeypatch, result, expected):
    async def workflow(**kwargs):
        return dict(result)

    monkeypatch.setattr(maf_workflow, "execute_maf_workflow_research", workflow)
    seed_run(task_env)
    start_execution()
    sock = Socket()
    main_module.websocket_connections["exec-1"] = [sock]

    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 5, None, None)

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed" and info["error"] == expected and info["current_task"] == "Failed"
    assert info["results"]["status"] == result["status"]
    assert sock.types() == ["error"] and sock.sent[0]["error"] == expected  # never a "complete" for a failed run
    run = await task_env.repository.get_run("run-1")
    assert run.status == "failed" and run.error_message == expected
    assert run.execution_details["tasks"][-1]["name"] == "workflow"
    assert run.execution_details["tasks"][-1]["status"] == "failed"
    assert run.research_report is None


@asyncio_test
async def test_unexpected_graph_errors_are_recorded_by_type_only(task_env, monkeypatch):
    async def workflow(**kwargs):
        raise RuntimeError("private topic text and https://api.example.invalid/search?q=secret-query")

    monkeypatch.setattr(maf_workflow, "execute_maf_workflow_research", workflow)
    seed_run(task_env)
    start_execution()
    sock = Socket()
    main_module.websocket_connections["exec-1"] = [sock]
    logs = record_logs(monkeypatch, main_module)

    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 5, None, None)

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed" and info["error"] == "Research failed (RuntimeError)"
    run = await task_env.repository.get_run("run-1")
    assert run.error_message == "Research failed (RuntimeError)"
    everything = json.dumps([info, sock.sent, run.model_dump(mode="json"), logs.records], default=str)
    for fragment in ("private topic", "secret-query", "api.example.invalid"):
        assert fragment not in everything


@asyncio_test
async def test_the_graph_task_fails_explicitly_without_a_model_runtime(task_env, monkeypatch):
    monkeypatch.setattr(main_module, "research_runtime", None)
    put_execution("exec-1")
    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 5, None, None)
    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed" and info["error"] == "Research model access is not configured"


@asyncio_test
async def test_the_graph_task_fails_fast_without_any_evidence_source(task_env):
    # Real workflow entry point: no documents and the web fallback is off, so nothing may be answered.
    put_execution("exec-1")
    await main_module.execute_maf_workflow_research_task("exec-1", "Topic", 5, None, None)
    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed"
    assert info["error"].startswith("No evidence source is available for this research run")
    assert task_env.model.calls == []  # no model call was made


# --------------------------------------------------------------------------- code task


CODE_RESULTS = {
    "research_plan": "PLAN",
    "core_concepts": "CC",
    "current_state": "CS",
    "applications": "AP",
    "challenges": "CH",
    "future_trends": "FT",
    "draft_report": "DRAFT",
    "final_report": "# FINAL\n\n## Sources\n\n[1] Doc\n    doc-1\n",
    "executive_summary": "SUMMARY",
    "validation_results": "VAL",
    "sources": [{"title": "Doc", "url": "doc-1", "source_type": "document", "content": ""}],
    "sources_count": 1,
    "raw_response": {"leak": SENTINEL},
}


@asyncio_test
async def test_the_code_task_records_success_in_both_result_slots_and_persists(task_env, monkeypatch):
    calls: List[Dict[str, Any]] = []

    async def pipeline(**kwargs):
        calls.append(kwargs)
        return dict(CODE_RESULTS)

    monkeypatch.setattr(main_module, "execute_research_programmatically", pipeline)
    seed_run(task_env)
    start_execution(
        mode="code",
        completed_tasks=[
            "Phase 1: Research Planning (sequential)",
            "Phase 2: Multi-Query Deep Research (12 unique sources)",
            "Phase 3-6: Synthesis, Validation, Finalization, Summarization (sequential)",
            "Fact-Checking Layer",
        ],
    )
    mine, other = Socket(), Socket()
    main_module.websocket_connections["exec-1"] = [mine]
    main_module.websocket_connections["exec-2"] = [other]
    context = document_context()

    await main_module.execute_code_based_research(
        "exec-1", task_env.registry, task_env.orchestrator, "Topic", "quick", 10, True, context, "gpt-5.4-mini"
    )

    (call,) = calls
    assert call["topic"] == "Topic" and call["depth"] == "quick" and call["max_sources"] == 10
    assert call["include_citations"] is True and call["document_context_data"] is context
    assert call["model_deployment"] == "gpt-5.4-mini"
    assert call["agent_registry"] is task_env.registry and call["orchestrator_instance"] is task_env.orchestrator

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "success" and info["result"] is info["results"]
    assert "raw_response" not in info["results"] and info["results"]["final_report"] == CODE_RESULTS["final_report"]
    assert mine.types() == ["complete"] and mine.sent[0]["status"] == "success" and other.sent == []

    run = await task_env.repository.get_run("run-1")
    assert run.status == "completed" and run.progress == 100.0
    assert run.research_report == CODE_RESULTS["final_report"] and run.summary == "SUMMARY"
    assert run.sources_analyzed == 1
    tasks = run.execution_details["tasks"]
    assert [t["agent"] for t in tasks] == ["planner", "researcher (concurrent)", "writer → reviewer → summarizer", "code-based"]
    assert tasks[0]["output"] == "PLAN"
    for heading, text in (("Core Concepts", "CC"), ("Current State", "CS"), ("Applications", "AP"),
                          ("Challenges", "CH"), ("Future Trends", "FT")):
        assert f"**{heading}:**\n{text}" in tasks[1]["output"]
    for heading, text in (("Draft Report (Writer)", "DRAFT"), ("Validation Results (Reviewer)", "VAL"),
                          ("Executive Summary (Summarizer)", "SUMMARY")):
        assert f"**{heading}:**\n{text}" in tasks[2]["output"]
    assert run.execution_details["execution_mode"] == "code"
    assert SENTINEL not in json.dumps(run.model_dump(mode="json"), default=str)


@asyncio_test
async def test_the_code_task_describes_a_phase_without_output_by_its_defaults(task_env, monkeypatch):
    async def pipeline(**kwargs):
        return {"final_report": "# FINAL\n\n## Sources\n"}

    monkeypatch.setattr(main_module, "execute_research_programmatically", pipeline)
    seed_run(task_env)
    start_execution(
        mode="code",
        completed_tasks=["Phase 2: Multi-Query Deep Research (3 unique sources)",
                         "Phase 3-6: Synthesis, Validation, Finalization, Summarization (sequential)"],
    )
    await main_module.execute_code_based_research(
        "exec-1", task_env.registry, task_env.orchestrator, "Topic", "quick", 10, True
    )
    run = await task_env.repository.get_run("run-1")
    tasks = run.execution_details["tasks"]
    assert tasks[0]["output"] == "Completed 5 concurrent research tasks"
    assert tasks[1]["output"] == "# FINAL\n\n## Sources\n"  # falls back to the final report


@asyncio_test
async def test_a_failing_code_pipeline_is_recorded_as_a_failed_run(task_env, monkeypatch):
    async def pipeline(**kwargs):
        raise maf_workflow.ResearchEvidenceError("No research findings could be produced for any research aspect")

    monkeypatch.setattr(main_module, "execute_research_programmatically", pipeline)
    seed_run(task_env)
    start_execution(mode="code")
    sock = Socket()
    main_module.websocket_connections["exec-1"] = [sock]

    await main_module.execute_code_based_research(
        "exec-1", task_env.registry, task_env.orchestrator, "Topic", "quick", 10, True
    )

    info = main_module.active_executions["exec-1"]
    assert info["status"] == "failed"
    assert info["error"] == "No research findings could be produced for any research aspect"
    assert sock.types() == ["error"]
    run = await task_env.repository.get_run("run-1")
    assert run.status == "failed" and run.error_message == info["error"]
    assert run.execution_details["tasks"][-1]["agent"] == "code"


@asyncio_test
async def test_unexpected_code_pipeline_errors_are_recorded_by_type_only(task_env, monkeypatch):
    async def pipeline(**kwargs):
        raise ValueError("private topic text")

    monkeypatch.setattr(main_module, "execute_research_programmatically", pipeline)
    start_execution(mode="code")
    await main_module.execute_code_based_research(
        "exec-1", task_env.registry, task_env.orchestrator, "Topic", "quick", 10, True
    )
    assert main_module.active_executions["exec-1"]["error"] == "Research failed (ValueError)"
