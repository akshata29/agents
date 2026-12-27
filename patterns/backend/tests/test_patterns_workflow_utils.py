"""``collect_contributions`` folds GA ``WorkflowEvent`` streams (driven by a scripted event source)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from agent_framework import AgentResponse, AgentResponseUpdate, Message

from common.workflow_utils import (
    Contribution,
    WorkflowFailedError,
    collect_contributions,
    contributions_from_data,
    forward_to_callback,
    to_api_records,
)


def _event(type_: str, data=None, executor_id=None, details=None):
    return SimpleNamespace(type=type_, data=data, executor_id=executor_id, details=details)


class _ScriptedWorkflow:
    """Stands in for a built Workflow: ``run(task, stream=True)`` yields a fixed event list."""

    def __init__(self, events):
        self.events = events
        self.calls = []

    def run(self, task, *, stream=False, **kwargs):
        self.calls.append((task, stream))

        async def _gen():
            for event in self.events:
                yield event

        return _gen()


def _update(text, author=None):
    return AgentResponseUpdate(contents=[{"type": "text", "text": text}], role="assistant", author_name=author)


@pytest.mark.asyncio
async def test_streaming_chunks_merge_per_executor_and_use_stream_true():
    wf = _ScriptedWorkflow(
        [
            _event("started"),
            _event("output", _update("Hel"), "Planner"),
            _event("output", _update("lo"), "Planner"),
            _event("output", _update("Bye"), "Writer"),
            _event("executor_completed", None, "Writer"),
        ]
    )
    seen = []
    result = await collect_contributions(wf, "task", on_contribution=seen.append)
    assert [(c.agent, c.text) for c in result] == [("Planner", "Hello"), ("Writer", "Bye")]
    assert [c.agent for c in seen] == ["Planner", "Writer"]
    assert wf.calls == [("task", True)]


@pytest.mark.asyncio
async def test_event_type_filter_selects_intermediate_only():
    wf = _ScriptedWorkflow(
        [
            _event("intermediate", AgentResponse(messages=[Message("assistant", ["a"], author_name="A")]), "A"),
            _event("output", AgentResponse(messages=[Message("assistant", ["agg"], author_name="agg")]), "aggregator"),
        ]
    )
    result = await collect_contributions(wf, "t", event_types=("intermediate",))
    assert [c.agent for c in result] == ["A"]


@pytest.mark.asyncio
async def test_failed_event_is_an_error_never_a_success():
    details = SimpleNamespace(error_type="ChatClientException", executor_id="Writer", message="boom")
    wf = _ScriptedWorkflow([_event("output", _update("partial"), "Writer"), _event("failed", details=details)])
    with pytest.raises(WorkflowFailedError, match="ChatClientException in Writer: boom"):
        await collect_contributions(wf, "t")


@pytest.mark.asyncio
async def test_on_event_observes_every_raw_event():
    wf = _ScriptedWorkflow([_event("magentic_orchestrator", "x"), _event("output", _update("z"), "m")])
    raw = []
    await collect_contributions(wf, "t", on_event=raw.append)
    assert [e.type for e in raw] == ["magentic_orchestrator", "output"]


def test_contributions_from_every_payload_shape():
    msgs = [Message("user", ["q"]), Message("assistant", ["a"], author_name="Writer")]
    assert [(c.agent, c.role) for c in contributions_from_data(msgs)] == [("assistant", "user"), ("Writer", "assistant")]
    resp = AgentResponse(messages=[Message("assistant", ["x"], author_name="R")])
    assert contributions_from_data(resp)[0].agent == "R"
    assert contributions_from_data(None) == []


def test_api_records_chain_and_skip_user_turns():
    items = [Contribution("user", "q", role="user"), Contribution("A", "1"), Contribution("B", "2")]
    records = to_api_records(items, "task", chained=True)
    assert [r["agent"] for r in records] == ["A", "B"]
    assert records[0]["input"] == "Output from user" and records[1]["input"] == "Output from A"
    assert set(records[0]) == {"agent", "input", "output", "timestamp"}


def test_forward_to_callback_adapts_signature():
    calls = []
    forward = forward_to_callback(lambda a, i, o: calls.append((a, i, o)), "task", chained=True)
    forward(Contribution("A", "1"))
    forward(Contribution("B", "2"))
    assert calls == [("A", "task", "1"), ("B", "Output from A", "2")]
    assert forward_to_callback(None, "t") is None
