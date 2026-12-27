"""Orchestration helpers on the GA ``agent_framework.orchestrations`` builders.

``SequentialBuilder`` / ``ConcurrentBuilder`` take their participants as constructor arguments
(the retired fluent participants-chaining call is gone) and workflows are consumed with
``workflow.run(task, stream=True)``, discriminating events by ``event.type``. Return shapes are the
ones the research pipeline already consumed, so callers keep reading ``result["results"]``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

import structlog
from agent_framework import AgentResponse, AgentResponseUpdate, Message
from agent_framework.orchestrations import ConcurrentBuilder, SequentialBuilder

from .observability import ObservabilityService
from .registry import AgentRegistry
from .settings import Settings

logger = structlog.get_logger(__name__)


class OrchestrationError(RuntimeError):
    """A workflow emitted a ``failed`` event. The message names the failing stage, never content."""


@dataclass(slots=True)
class ExecutionContext:
    """Result metadata for an orchestration run."""

    id: str
    pattern_name: str
    agents: List[str]
    result: Dict[str, Any]
    started_at: datetime
    ended_at: datetime
    metadata: Dict[str, Any]


@dataclass(slots=True)
class _Part:
    """One contribution folded out of workflow events."""

    agent: str
    text: str
    role: str = "assistant"


@dataclass(slots=True)
class _Run:
    """The streamed updates of ONE agent response.

    The framework, not this module, merges them: ``AgentResponse.from_updates`` applies every update's
    ``merge_mode``. A provider that streams the text in deltas and then repeats the COMPLETE text in a final
    ``replace`` update (the Responses API does, via ``response.output_text.done``) therefore yields the text
    once, where joining ``update.text`` would hand back every report and summary twice.
    """

    key: str
    source: str
    updates: List[AgentResponseUpdate] = field(default_factory=list)

    def to_part(self) -> _Part:
        author = next((update.author_name for update in self.updates if update.author_name), None)
        return _Part(author or self.key, AgentResponse.from_updates(self.updates).text or "")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parts_from_data(data: Any, fallback: str) -> List[_Part]:
    """Normalise any workflow output payload (update chunk, response, message list) into parts."""
    if data is None:
        return []
    if isinstance(data, Message):
        return [_Part(data.author_name or fallback, data.text or "", str(data.role))]
    if isinstance(data, AgentResponse):
        parts = [_Part(m.author_name or fallback, m.text or "", str(m.role)) for m in data.messages]
        return parts or [_Part(fallback, data.text or "")]
    if isinstance(data, AgentResponseUpdate):
        return [_Part(data.author_name or fallback, data.text or "")]
    if isinstance(data, (list, tuple)):
        out: List[_Part] = []
        for item in data:
            out.extend(_parts_from_data(item, fallback))
        return out
    text = getattr(data, "text", None)
    return [_Part(fallback, text)] if isinstance(text, str) else []


class ResearchOrchestrator:
    """Runs registered GA agents through the sequential / concurrent orchestration builders."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        agent_registry: Optional[AgentRegistry] = None,
        observability: Optional[ObservabilityService] = None,
    ) -> None:
        self._settings = settings or Settings()
        self._registry = agent_registry or AgentRegistry(self._settings)
        self._observability = observability or ObservabilityService(self._settings)
        logger.info("Research orchestrator initialised")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def execute(
        self,
        *,
        task: str | Message | Sequence[Message],
        pattern: str,
        agents: Sequence[str],
        tools: Optional[Iterable[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> ExecutionContext:
        """Execute a GA orchestration pattern (``sequential`` or ``concurrent``)."""

        pattern_name = pattern.lower()
        pattern_agents = list(agents)
        logger.info("Starting orchestration run", pattern=pattern_name, agents=pattern_agents)
        start = _now()

        if pattern_name == "sequential":
            result = await self.execute_sequential(task, pattern_agents, tools=tools)
        elif pattern_name == "concurrent":
            result = await self.execute_concurrent(task, pattern_agents, tools=tools)
        else:
            raise ValueError(f"Unsupported pattern '{pattern}'. Expected 'sequential' or 'concurrent'.")

        context = ExecutionContext(
            id=str(uuid.uuid4()),
            pattern_name=pattern_name,
            agents=pattern_agents,
            result=result,
            started_at=start,
            ended_at=_now(),
            metadata=metadata or {},
        )

        self._observability.record_event(
            "maf.orchestrator.execute",
            pattern=pattern_name,
            duration=(context.ended_at - start).total_seconds(),
            agents=pattern_agents,
        )
        return context

    async def execute_sequential(
        self,
        task: str | Message | Sequence[Message],
        agent_ids: Sequence[str],
        *,
        tools: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Run agents in order; each sees the conversation so far and appends its contribution."""

        agents = list(agent_ids)
        agent_instances: List[Any] = []
        display_names: List[str] = []
        for name in agents:
            agent = await self._registry.get_agent(name)
            agent_instances.append(agent)
            display_names.append(getattr(agent, "name", None) or name)

        if tools:
            logger.debug("Tools parameter acknowledged", tools=list(tools))

        # ``output_from="all"`` surfaces every participant (the GA default is only the last one).
        workflow = SequentialBuilder(participants=agent_instances, output_from="all").build()
        parts = await self._collect(workflow, self._normalise_messages(task), event_types=("output",))

        mapping = dict(zip(display_names, agents))
        results: List[Dict[str, Any]] = []
        for part in parts:
            if part.role == "user" or not part.text:
                continue
            agent_name = mapping.get(part.agent)
            if agent_name is None:
                index = len(results)
                agent_name = agents[index] if index < len(agents) else part.agent or "assistant"
            results.append({"agent": agent_name, "content": part.text, "timestamp": _now().isoformat()})

        summary = results[-1]["content"] if results else None
        logger.info("Sequential pattern completed", agent_results=len(results))
        return {
            "pattern": "sequential",
            "task": self._summarise_task(task),
            "agents": agents,
            "results": results,
            "summary": summary,
        }

    async def execute_concurrent(
        self,
        task: str | Message | Sequence[Message],
        agent_ids: Sequence[str],
        *,
        tools: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Run agents in parallel on the same input; each agent's own response is returned."""

        agents = list(agent_ids)
        agent_instances: List[Any] = []
        display_names: List[str] = []
        for name in agents:
            agent = await self._registry.get_agent(name)
            agent_instances.append(agent)
            display_names.append(getattr(agent, "name", None) or name)

        if len(agent_instances) < 2:
            raise ValueError("Concurrent execution requires at least two agents")

        if tools:
            logger.debug("Tools parameter acknowledged", tools=list(tools))

        # The GA default output is ONE aggregated response; per-agent attribution comes from the
        # ``intermediate`` events enabled by ``intermediate_output_from="all"``.
        workflow = ConcurrentBuilder(participants=agent_instances, intermediate_output_from="all").build()
        parts = await self._collect(workflow, self._normalise_messages(task), event_types=("intermediate",))

        aggregated: Dict[str, List[str]] = {}
        for part in parts:
            if part.text:
                aggregated.setdefault(part.agent, []).append(part.text)

        mapping = dict(zip(display_names, agents))
        by_registry_name = {mapping.get(display, display): "\n".join(texts) for display, texts in aggregated.items()}
        results = [
            {"agent": agent, "content": by_registry_name.get(agent, ""), "timestamp": _now().isoformat()}
            for agent in agents
        ]
        summary_parts = [entry["content"] for entry in results if entry["content"]]
        summary = "\n".join(summary_parts) if summary_parts else None

        logger.info("Concurrent pattern completed", agent_results=len(results))
        return {
            "pattern": "concurrent",
            "task": self._summarise_task(task),
            "agents": agents,
            "results": results,
            "summary": summary,
        }

    async def execute_agent(
        self,
        *,
        agent_name: str,
        input_message: str | Message | Sequence[Message],
        execution_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run one registered agent and return its textual output."""

        agent = await self._registry.get_agent(agent_name)
        response = await agent.run(input_message)
        output = (response.text if response is not None else "") or ""

        logger.info("Agent executed", agent=agent_name, execution_id=execution_id, output_chars=len(output))
        return {"agent": agent_name, "output": output, "execution_id": execution_id}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    async def _collect(workflow: Any, messages: List[Message], *, event_types: Sequence[str]) -> List[_Part]:
        """Stream ``workflow.run`` and fold events into ordered per-agent parts.

        Each agent's streamed updates are gathered into one run and merged by the framework (see
        :class:`_Run`), so a run is correct whether the provider streams deltas only or deltas plus a final
        ``replace`` snapshot, and whether agents stream one after another or interleaved. Whole responses /
        message lists are expanded message by message. A ``failed`` event raises :class:`OrchestrationError`
        (a failed run is never reported as success), naming the error type and executor only.
        """
        entries: List[Union[_Run, _Part]] = []
        open_runs: Dict[str, _Run] = {}

        async for event in workflow.run(messages, stream=True):
            if event.type == "failed":
                details = getattr(event, "details", None)
                kind = getattr(details, "error_type", None) or "workflow failed"
                where = getattr(details, "executor_id", None)
                raise OrchestrationError(f"{kind} in {where}" if where else str(kind))
            source = getattr(event, "executor_id", None) or "assistant"
            if event.type == "executor_invoked":
                # A new invocation of an executor is a new response, never a continuation of the last one.
                for key in [key for key, run in open_runs.items() if run.source == source]:
                    del open_runs[key]
                continue
            if event.type not in event_types:
                continue
            data = event.data
            if isinstance(data, AgentResponseUpdate):
                key = data.author_name or source
                run = open_runs.get(key)
                if run is None:
                    run = open_runs[key] = _Run(key=key, source=source)
                    entries.append(run)
                run.updates.append(data)
                continue
            entries.extend(part for part in _parts_from_data(data, source) if part.text.strip())

        parts: List[_Part] = []
        for entry in entries:
            part = entry.to_part() if isinstance(entry, _Run) else entry
            if part.text.strip():
                parts.append(part)
        return parts

    @staticmethod
    def _normalise_messages(task: str | Message | Sequence[Message]) -> List[Message]:
        if isinstance(task, Message):
            return [task]
        if isinstance(task, (list, tuple)):
            return list(task)
        return [Message("user", [str(task)])]

    @staticmethod
    def _summarise_task(task: str | Message | Sequence[Message]) -> str:
        if isinstance(task, str):
            return task[:120]
        if isinstance(task, Message):
            return (task.text or "")[:120]
        if isinstance(task, Sequence) and task:
            return ResearchOrchestrator._summarise_task(task[0])
        return ""


__all__ = ["ResearchOrchestrator", "OrchestrationError", "ExecutionContext"]
