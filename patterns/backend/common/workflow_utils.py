"""
Workflow helpers shared by every pattern (GA ``agent_framework`` ``WorkflowEvent`` model).

GA facts these helpers encode (verified live against agent-framework-core 1.27 /
agent-framework-orchestrations 1.4.2, see the P02-T01 change record):

* ``workflow.run(task, stream=True)`` returns an async stream of ``WorkflowEvent``; events are
  discriminated by ``event.type`` (``"output"``, ``"intermediate"``, ``"failed"``,
  ``"executor_completed"``, ``"request_info"`` ...). There are no per-kind event classes.
* An agent participant surfaces ``AgentResponseUpdate`` chunks while streaming (``AgentResponse``
  when not streaming); a custom/group-chat executor surfaces ``list[Message]``.
* Which participants surface as ``output`` vs ``intermediate`` is chosen on the builder with
  ``output_from=`` / ``intermediate_output_from=``; unlisted participants are hidden.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Iterable, List, Optional, Sequence

from agent_framework import AgentResponse, AgentResponseUpdate, Message

logger = logging.getLogger(__name__)

ContributionCallback = Callable[["Contribution"], Optional[Awaitable[None]]]


class WorkflowFailedError(RuntimeError):
    """The workflow emitted a ``failed`` event (``event.type == "failed"``)."""


@dataclass
class Contribution:
    """One agent/participant contribution to a workflow run."""

    agent: str
    text: str
    role: str = "assistant"
    timestamp: str = ""

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now().isoformat()


def _from_message(message: Message, fallback: str) -> Contribution:
    return Contribution(agent=message.author_name or fallback, text=message.text or "", role=str(message.role))


def contributions_from_data(data: Any, fallback: str = "assistant") -> List[Contribution]:
    """Normalise any workflow output payload into contributions."""
    if data is None:
        return []
    if isinstance(data, Message):
        return [_from_message(data, fallback)]
    if isinstance(data, AgentResponse):
        return [_from_message(m, fallback) for m in data.messages] or [Contribution(fallback, data.text or "")]
    if isinstance(data, (list, tuple)):
        out: List[Contribution] = []
        for item in data:
            out.extend(contributions_from_data(item, fallback))
        return out
    if isinstance(data, AgentResponseUpdate):
        return [Contribution(data.author_name or fallback, data.text or "")]
    text = getattr(data, "text", None)
    return [Contribution(fallback, text if isinstance(text, str) else str(data))]


async def _emit(callback: Optional[ContributionCallback], contribution: Contribution) -> None:
    if callback is None:
        return
    result = callback(contribution)
    if result is not None:
        await result


async def collect_contributions(
    workflow: Any,
    task: Any,
    *,
    event_types: Sequence[str] = ("output",),
    on_contribution: Optional[ContributionCallback] = None,
    on_event: Optional[Callable[[Any], Optional[Awaitable[None]]]] = None,
    skip_empty: bool = True,
    **run_kwargs: Any,
) -> List[Contribution]:
    """Run ``workflow.run(task, stream=True)`` and fold events into ordered per-agent contributions.

    Streaming ``AgentResponseUpdate`` chunks are merged per source executor; whole
    ``AgentResponse`` / ``list[Message]`` payloads are expanded message by message. A ``failed``
    event raises :class:`WorkflowFailedError` (a failed run is never reported as success).
    ``on_event`` observes every raw ``WorkflowEvent`` (progress ledgers, executor lifecycle ...).
    """
    contributions: List[Contribution] = []
    buffer: List[str] = []
    current: Optional[str] = None

    async def flush() -> None:
        nonlocal current, buffer
        if current is not None:
            item = Contribution(agent=current, text="".join(buffer))
            if item.text.strip() or not skip_empty:
                contributions.append(item)
                await _emit(on_contribution, item)
        current, buffer = None, []

    async for event in workflow.run(task, stream=True, **run_kwargs):
        if on_event is not None:
            observed = on_event(event)
            if observed is not None:
                await observed
        if event.type == "failed":
            await flush()
            details = getattr(event, "details", None)
            where = getattr(details, "executor_id", None)
            kind = getattr(details, "error_type", None)
            message = getattr(details, "message", None) or details or "workflow failed"
            raise WorkflowFailedError(f"{kind or 'workflow failed'}{f' in {where}' if where else ''}: {message}")
        if event.type not in event_types:
            continue
        data = event.data
        source = getattr(event, "executor_id", None) or "assistant"
        if isinstance(data, AgentResponseUpdate):
            key = data.author_name or source
            if key != current:
                await flush()
                current = key
            buffer.append(data.text or "")
            continue
        await flush()
        for item in contributions_from_data(data, source):
            if item.text.strip() or not skip_empty:
                contributions.append(item)
                await _emit(on_contribution, item)
    await flush()
    return contributions


def forward_to_callback(
    agent_callback: Optional[Callable[[str, str, str], Any]], task: str, *, chained: bool = False
) -> Optional[ContributionCallback]:
    """Adapt the API's ``(agent, input, output)`` activity callback to a contribution callback."""
    if agent_callback is None:
        return None
    state = {"previous": None}

    def _forward(item: Contribution) -> None:
        if item.role == "user":
            state["previous"] = item.agent
            return
        agent_input = f"Output from {state['previous']}" if chained and state["previous"] else task
        state["previous"] = item.agent
        agent_callback(item.agent, agent_input, item.text)

    return _forward


def to_api_records(
    contributions: Iterable[Contribution],
    task: str,
    *,
    chained: bool = False,
    include_user: bool = False,
) -> List[dict]:
    """Shape contributions for the REST API: ``{agent, input, output, timestamp}``."""
    records: List[dict] = []
    previous = None
    for item in contributions:
        if item.role == "user" and not include_user:
            previous = item.agent
            continue
        records.append(
            {
                "agent": item.agent,
                "input": (f"Output from {previous}" if chained and previous else task),
                "output": item.text,
                "timestamp": item.timestamp,
            }
        )
        previous = item.agent
    return records
