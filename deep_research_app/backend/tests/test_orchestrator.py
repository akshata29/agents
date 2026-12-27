"""Sequential / concurrent orchestration on the GA ``agent_framework.orchestrations`` builders.

UNIT-TEST DOUBLE: the chat client is a local function behind real GA ``Agent`` objects, a real
``SequentialBuilder`` / ``ConcurrentBuilder`` and the real ``ResearchOrchestrator``. These tests prove event
handling and return shapes, not model quality or provider connectivity. The double streams the way the real
Responses provider does (append deltas, then the COMPLETE text again in a final ``replace`` update): that shape
was observed live through Caldova APIM and is what once made every ``code``-pipeline report and summary appear
twice, so it is pinned here.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from accelerator_common.foundry import ModelRole
from agent_framework import AgentResponse, AgentResponseUpdate, Content, Message
from conftest import make_fake_chat_client, make_runtime, persona_of

from app.maf import AgentRegistry, OrchestrationError, ResearchOrchestrator, Settings


def _reply(messages, options):
    persona = persona_of(messages, options)
    for name in ("writer", "reviewer", "summarizer"):
        if f"you are the {name}" in persona:
            return f"output of the {name}"
    return "other output"


async def _orchestrator(client):
    runtime = make_runtime(client=client)
    registry = AgentRegistry()
    for name in ("writer", "reviewer", "summarizer"):
        agent = runtime.build_agent(
            ModelRole.SPECIALIST, name=name, instructions=f"You are the {name}.", temperature=0.2, max_tokens=500
        )
        await registry.register_agent(name, agent)
    return ResearchOrchestrator(Settings(), agent_registry=registry)


@pytest.mark.asyncio
async def test_sequential_returns_each_agents_contribution_in_order_without_the_user_message():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    result = await orchestrator.execute_sequential("the user task", ["writer", "reviewer", "summarizer"])

    assert result["pattern"] == "sequential"
    assert result["agents"] == ["writer", "reviewer", "summarizer"]
    assert [r["agent"] for r in result["results"]] == ["writer", "reviewer", "summarizer"]
    assert [r["content"] for r in result["results"]] == [
        "output of the writer",
        "output of the reviewer",
        "output of the summarizer",
    ]
    assert result["summary"] == "output of the summarizer"
    assert result["task"] == "the user task"
    assert all(r["content"] != "the user task" for r in result["results"])


@pytest.mark.asyncio
async def test_concurrent_returns_each_agents_own_response():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    result = await orchestrator.execute_concurrent("the user task", ["writer", "reviewer"])

    by_agent = {r["agent"]: r["content"] for r in result["results"]}
    assert by_agent == {"writer": "output of the writer", "reviewer": "output of the reviewer"}
    assert result["pattern"] == "concurrent"


@pytest.mark.asyncio
async def test_concurrent_needs_at_least_two_agents():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    with pytest.raises(ValueError):
        await orchestrator.execute_concurrent("task", ["writer"])


@pytest.mark.asyncio
async def test_execute_dispatches_known_patterns_and_rejects_unknown_ones():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    context = await orchestrator.execute(task="t", pattern="Sequential", agents=["writer", "reviewer"])
    assert context.pattern_name == "sequential"
    assert context.result["summary"] == "output of the reviewer"
    with pytest.raises(ValueError):
        await orchestrator.execute(task="t", pattern="magentic", agents=["writer"])


@pytest.mark.asyncio
async def test_a_model_failure_raises_orchestration_error_without_provider_text():
    def boom(messages, options):
        raise RuntimeError("provider detail that must not leak")

    orchestrator = await _orchestrator(make_fake_chat_client(boom))
    with pytest.raises(OrchestrationError) as excinfo:
        await orchestrator.execute_sequential("task", ["writer", "reviewer"])
    assert "must not leak" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_execute_agent_returns_the_text_and_has_no_legacy_context_parameter():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    out = await orchestrator.execute_agent(agent_name="reviewer", input_message="please review", execution_id="e-1")
    assert out == {"agent": "reviewer", "output": "output of the reviewer", "execution_id": "e-1"}
    with pytest.raises(TypeError):
        await orchestrator.execute_agent(agent_name="reviewer", input_message="x", context={"a": 1})  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_unknown_agent_is_a_key_error():
    orchestrator = await _orchestrator(make_fake_chat_client(_reply))
    with pytest.raises(KeyError):
        await orchestrator.execute_agent(agent_name="nobody", input_message="x")


# ---------------------------------------------------------------------------
# Streaming fidelity: the live provider repeats the complete text in a final ``replace`` update
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_double_streams_like_the_real_provider_so_naive_joining_would_double_the_text():
    """Fidelity guard: if this fails, the double was simplified and the doubling regression is no longer covered."""
    client = make_fake_chat_client(_reply)
    orchestrator = await _orchestrator(client)
    agent = await orchestrator._registry.get_agent("writer")  # noqa: SLF001 - reading the double's agent

    stream = agent.run("please write", stream=True)
    updates = [update async for update in stream]
    text_updates = [update for update in updates if update.text]
    reply = "output of the writer"

    assert len(text_updates) > 2, "the provider streams several deltas"
    assert text_updates[-1].text == reply and text_updates[-1].contents[0].merge_mode == "replace"
    assert "".join(update.text for update in text_updates) == reply + reply  # what naive joining would return
    assert AgentResponse.from_updates(updates).text == reply  # what the framework's own merge returns
    assert (await stream.get_final_response()).text == reply


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_final_text", [True, False], ids=["deltas+replace-snapshot", "deltas-only"])
async def test_sequential_replies_are_never_doubled_whatever_the_provider_streams(repeat_final_text):
    orchestrator = await _orchestrator(make_fake_chat_client(_reply, repeat_final_text=repeat_final_text))
    result = await orchestrator.execute_sequential("the user task", ["writer", "reviewer", "summarizer"])

    assert [r["content"] for r in result["results"]] == [
        "output of the writer",
        "output of the reviewer",
        "output of the summarizer",
    ]
    assert result["summary"] == "output of the summarizer"


@pytest.mark.asyncio
async def test_a_long_report_streamed_in_many_chunks_comes_back_whole_and_once():
    report = "# Report\n\n" + "\n\n".join(f"Paragraph {i}: grounded finding [1]." for i in range(40)) + "\n\n## Sources\n\n[1] note.md\n    doc-1\n"

    def reply(messages, options):
        return report if "you are the writer" in persona_of(messages, options) else "short"

    orchestrator = await _orchestrator(make_fake_chat_client(reply, stream_chunks=25))
    result = await orchestrator.execute_sequential("task", ["writer", "reviewer"])

    assert result["results"][0] == {**result["results"][0], "agent": "writer", "content": report}
    assert result["results"][0]["content"].count("## Sources") == 1


@pytest.mark.asyncio
async def test_concurrent_agents_streaming_interleaved_chunks_keep_each_reply_whole():
    """Interleaved chunk streams must not fragment a reply with stray newlines (they once did)."""
    orchestrator = await _orchestrator(make_fake_chat_client(_reply, stream_chunks=9))
    result = await orchestrator.execute_concurrent("the user task", ["writer", "reviewer", "summarizer"])

    assert {r["agent"]: r["content"] for r in result["results"]} == {
        "writer": "output of the writer",
        "reviewer": "output of the reviewer",
        "summarizer": "output of the summarizer",
    }
    assert result["summary"] == "\n".join(
        ["output of the writer", "output of the reviewer", "output of the summarizer"]
    )


# ---------------------------------------------------------------------------
# ``_collect`` on scripted events (no model): invocation boundaries, whole responses, failures
# ---------------------------------------------------------------------------
class _ScriptedWorkflow:
    """Stands in for a built GA workflow: ``run(messages, stream=True)`` replays the given events."""

    def __init__(self, events):
        self._events = events

    async def run(self, messages, *, stream):
        assert stream is True
        for event in self._events:
            yield event


def _update(text, *, author="writer", mode="append", message_id="m-1"):
    return AgentResponseUpdate(
        contents=[Content.from_text(text=text, merge_mode=mode)], role="assistant", author_name=author, message_id=message_id
    )


def _event(kind, *, executor="writer", data=None, details=None):
    return SimpleNamespace(type=kind, executor_id=executor, data=data, details=details)


@pytest.mark.asyncio
async def test_collect_merges_deltas_then_applies_the_final_replace_snapshot_once():
    workflow = _ScriptedWorkflow(
        [
            _event("executor_invoked"),
            _event("output", data=_update("Hel")),
            _event("output", data=_update("lo")),
            _event("output", data=_update("Hello", mode="replace")),
            _event("output", data=AgentResponseUpdate(contents=[], author_name=None)),  # the framework's empty tail
            _event("executor_completed"),
        ]
    )
    parts = await ResearchOrchestrator._collect(workflow, [], event_types=("output",))  # noqa: SLF001

    assert [(p.agent, p.text) for p in parts] == [("writer", "Hello")]


@pytest.mark.asyncio
async def test_collect_treats_a_second_invocation_of_an_executor_as_a_second_response():
    workflow = _ScriptedWorkflow(
        [
            _event("executor_invoked"),
            _event("output", data=_update("first")),
            _event("executor_completed"),
            _event("executor_invoked"),
            _event("output", data=_update("second", message_id="m-2")),
            _event("executor_completed"),
        ]
    )
    parts = await ResearchOrchestrator._collect(workflow, [], event_types=("output",))  # noqa: SLF001

    assert [p.text for p in parts] == ["first", "second"]


@pytest.mark.asyncio
async def test_collect_keeps_interleaved_agents_apart_and_drops_blank_runs():
    workflow = _ScriptedWorkflow(
        [
            _event("executor_invoked", executor="a"),
            _event("executor_invoked", executor="b"),
            _event("executor_invoked", executor="c"),
            _event("output", executor="a", data=_update("A1 ", author="a")),
            _event("output", executor="b", data=_update("B1 ", author="b")),
            _event("output", executor="a", data=_update("A2", author="a")),
            _event("output", executor="b", data=_update("B2", author="b")),
            _event("output", executor="c", data=_update("   ", author="c")),
        ]
    )
    parts = await ResearchOrchestrator._collect(workflow, [], event_types=("output",))  # noqa: SLF001

    assert [(p.agent, p.text) for p in parts] == [("a", "A1 A2"), ("b", "B1 B2")]


@pytest.mark.asyncio
async def test_collect_expands_whole_responses_and_ignores_other_event_types():
    whole = AgentResponse(messages=[Message("assistant", ["whole reply"], author_name="reviewer")])
    workflow = _ScriptedWorkflow(
        [
            _event("started", executor=None),
            _event("intermediate", executor="x", data=_update("not requested")),
            _event("output", executor="reviewer", data=whole),
        ]
    )
    parts = await ResearchOrchestrator._collect(workflow, [], event_types=("output",))  # noqa: SLF001

    assert [(p.agent, p.text) for p in parts] == [("reviewer", "whole reply")]


@pytest.mark.asyncio
async def test_collect_raises_a_content_free_error_for_a_failed_event():
    workflow = _ScriptedWorkflow(
        [
            _event("output", data=_update("partial text that must not be returned")),
            _event(
                "failed",
                executor=None,
                details=SimpleNamespace(error_type="RuntimeError", executor_id="writer", message="provider detail"),
            ),
        ]
    )
    with pytest.raises(OrchestrationError) as excinfo:
        await ResearchOrchestrator._collect(workflow, [], event_types=("output",))  # noqa: SLF001

    assert str(excinfo.value) == "RuntimeError in writer"
