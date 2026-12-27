"""Pattern wiring on GA ``agent_framework.orchestrations`` with a local chat-client double (no live calls).

These tests exercise the real GA builders and workflow runtime; only the model is a test double.
Live behaviour against the APIM gateway is proven separately by ``validate.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from agent_framework import Message

from common.workflow_utils import Contribution


@pytest.mark.asyncio
async def test_sequential_runs_each_agent_in_order(agent_factory):
    from sequential.sequential import run_sequential_orchestration

    seen = []
    records = await run_sequential_orchestration("Plan a tea shop", agent_callback=lambda a, i, o: seen.append(a), factory=agent_factory)
    assert [r["agent"] for r in records] == ["Planner", "Researcher", "Writer", "Reviewer"]
    assert records[0]["input"] == "Plan a tea shop" and records[1]["input"] == "Output from Planner"
    assert seen == ["Planner", "Researcher", "Writer", "Reviewer"]
    assert all(r["output"].strip() for r in records)


@pytest.mark.asyncio
async def test_concurrent_returns_one_record_per_participant(agent_factory):
    from concurrent_pattern.concurrent import run_concurrent_orchestration

    records = await run_concurrent_orchestration("Evaluate remote work", factory=agent_factory)
    assert sorted(r["agent"] for r in records) == ["ProsCons", "RiskAssessor", "Summarizer"]
    assert {r["input"] for r in records} == {"Evaluate remote work"}


@pytest.mark.asyncio
async def test_group_chat_terminates_when_moderator_concludes(agent_factory):
    from group_chat.group_chat import run_group_chat_orchestration

    records = await run_group_chat_orchestration("Write a tagline", factory=agent_factory, max_iterations=3)
    assert [r["agent"] for r in records] == ["Writer", "Reviewer", "Moderator"]


@pytest.mark.asyncio
async def test_group_chat_respects_max_rounds_when_never_concluded():
    from accelerator_common.foundry import FoundryRuntimeFactory
    from common.agents import AgentFactory
    from conftest import TokenCred, make_fake_chat_client
    from group_chat.group_chat import run_group_chat_orchestration

    client = make_fake_chat_client(lambda m, o: "keep going. DECISION: CONTINUE")
    runtime = FoundryRuntimeFactory(project_endpoint="https://p.invalid", credential=TokenCred())
    factory = AgentFactory(runtime=runtime, chat_client=client)
    records = await run_group_chat_orchestration("t", factory=factory, max_iterations=2)
    assert len(records) == 6  # 3 speakers x 2 iterations, then max_rounds stops it


def test_group_chat_selection_and_termination_functions():
    from group_chat.group_chat import moderator_concluded, select_next_speaker

    names = {"Writer": "w", "Reviewer": "r", "Moderator": "m"}
    pick = lambda n: select_next_speaker(SimpleNamespace(current_round=n, participants=names, conversation=[]))  # noqa: E731
    assert [pick(i) for i in range(4)] == ["Writer", "Reviewer", "Moderator", "Writer"]
    assert moderator_concluded([Message("assistant", ["ok decision: conclude"], author_name="Moderator")])
    assert not moderator_concluded([Message("assistant", ["DECISION: CONCLUDE"], author_name="Writer")])
    assert not moderator_concluded([])


def test_handoff_workflow_builds_and_terminates_on_specialist_answer(agent_factory):
    from handoff.handoff import SPECIALISTS, build_handoff_workflow, specialist_answered

    workflow = build_handoff_workflow(agent_factory)  # build() validates history-persistence + topology
    assert workflow is not None
    router_turn = Message("assistant", ["routing"], author_name="Router")
    answer = Message("assistant", ["Here is your refund"], author_name=SPECIALISTS[1])
    assert not specialist_answered([Message("user", ["hi"]), router_turn])
    assert specialist_answered([Message("user", ["hi"]), router_turn, answer])
    assert not specialist_answered([])


def test_handoff_without_history_persistence_flag_is_rejected_by_ga(agent_factory):
    """Documents the GA contract the pattern satisfies via ``AgentFactory.derive``."""
    from agent_framework.orchestrations import HandoffBuilder

    a, b = agent_factory.create_router_agent(), agent_factory.create_status_agent()
    with pytest.raises(ValueError, match="require_per_service_call_history_persistence"):
        HandoffBuilder(participants=[a, b]).with_start_agent(a).build()


def test_magentic_workflow_builds_with_manager_agent(agent_factory):
    from magentic.magentic import build_magentic_workflow

    assert build_magentic_workflow(agent_factory, max_round_count=4) is not None


def test_task_ledger_follows_orchestrator_events():
    from magentic.magentic import TaskLedger

    class GroupChatRequestSentEvent:
        participant_name = "Writer"

    class GroupChatResponseReceivedEvent:
        participant_name = "Writer"

    ledger = TaskLedger()
    ledger.observe(SimpleNamespace(type="group_chat", data=GroupChatRequestSentEvent()))
    assert ledger.get_progress_summary().startswith("Progress: 0/1")
    ledger.observe(SimpleNamespace(type="group_chat", data=GroupChatResponseReceivedEvent()))
    assert ledger.get_progress_summary().startswith("Progress: 1/1")
    ledger.observe(SimpleNamespace(type="magentic_orchestrator", data=SimpleNamespace(event_type=SimpleNamespace(value="plan_created"))))
    snap = ledger.snapshot()
    assert snap["summary"].startswith("Progress: 2/2") and {t["id"] for t in snap["tasks"]} == {"STEP_WRITER", "PLAN"}


def test_react_role_gated_tools(agent_factory):
    from react.react import admin_data_export, tools_for_role

    client = agent_factory.chat_client.__class__  # noqa: F841 - fake has no hosted tool factories
    hosted = SimpleNamespace(
        get_web_search_tool=lambda: "web",
        get_code_interpreter_tool=lambda: "code",
        get_file_search_tool=lambda **kw: ("file", tuple(kw["vector_store_ids"])),
    )
    viewer = tools_for_role("viewer", hosted)
    assert viewer == ["web"]
    doc = tools_for_role("doc-reader", hosted)
    assert doc[0] == "web" and type(doc[1]).__name__ == "MCPStreamableHTTPTool"
    analyst = tools_for_role("analyst", hosted)
    assert "code" in analyst and not any(t is admin_data_export for t in analyst)
    admin = tools_for_role("admin", hosted, vector_store_id="vs_1")
    assert ("file", ("vs_1",)) in admin and admin_data_export in admin


def test_admin_export_requires_admin_role(monkeypatch):
    from react.react import admin_data_export

    monkeypatch.setenv("USER_ROLE", "viewer")
    with pytest.raises(PermissionError):
        admin_data_export.func("json")
    monkeypatch.setenv("USER_ROLE", "admin")
    assert "json" in admin_data_export.func("json")


def test_react_json_extraction_tolerates_prose_and_citations():
    from react.react import _dedupe_by_url, _first_json_array, _first_json_obj

    assert _first_json_obj('noise ```json\n{"a": 1}\n``` trailing {"b": 2}') == {"a": 1}
    assert _first_json_array('See [1] for details: [{"url": "u"}] and cite [2].') == [{"url": "u"}]
    assert _first_json_array("no json") is None
    assert _dedupe_by_url([{"url": "u"}, {"url": "u"}, {"url": ""}, "x"]) == [{"url": "u"}]


def test_vector_store_upload_uses_project_openai_client_not_agents_sdk(tmp_path):
    from react.react import build_vector_store_for_pdf

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    calls = {}

    class _Files:
        def upload_and_poll(self, **kw):
            calls["upload"] = kw["vector_store_id"]

    class _VS:
        files = _Files()

        def create(self, **kw):
            calls["name"] = kw["name"]
            return SimpleNamespace(id="vs_123")

    project = SimpleNamespace(get_openai_client=lambda: SimpleNamespace(vector_stores=_VS()))
    assert build_vector_store_for_pdf(str(pdf), project_client=project) == "vs_123"
    assert calls == {"name": "vs_doc", "upload": "vs_123"}
    with pytest.raises(FileNotFoundError):
        build_vector_store_for_pdf(str(tmp_path / "missing.pdf"), project_client=project)


def test_contribution_dataclass_defaults():
    assert Contribution("a", "b").timestamp
