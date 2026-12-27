"""Thin orchestration layer built on Microsoft Agent Framework workflows."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Sequence

import structlog

from agent_framework import AgentResponse, BaseAgent, Message
from agent_framework.orchestrations import ConcurrentBuilder, SequentialBuilder

logger = structlog.get_logger(__name__)


class WorkflowExecutionError(RuntimeError):
    """Raised when an orchestration workflow reports a failure event."""


class _ContextBoundAgent(BaseAgent):
    """Deliver structured context to a specialist through the MAF workflow interface."""

    def __init__(self, agent: Any, context: Mapping[str, Any]) -> None:
        super().__init__(id=agent.id, name=agent.name, description=agent.description)
        self._agent = agent
        self._context = deepcopy(dict(context))

    def run(self, messages: Any = None, *, stream: bool = False, session: Any = None, **kwargs: Any):
        return self._agent.run(messages, stream=stream, session=session, context=deepcopy(self._context), **kwargs)


@dataclass(slots=True)
class WorkflowResult:
    """Represents the condensed outcome of a workflow execution."""

    messages: List[Message]

    def last_text(self) -> str:
        """Return the text content of the final message, if available."""
        if not self.messages:
            return ""
        last = self.messages[-1]
        return last.text if hasattr(last, "text") else ""


class MAFOrchestrator:
    """Coordinates registered agents using Sequential or Concurrent workflows."""

    def __init__(self) -> None:
        self._agents: Dict[str, object] = {}
        logger.info("Financial MAF orchestrator initialised")

    def register_agent(self, name: str, agent: object) -> None:
        """Register a MAF-compatible agent for workflow execution."""
        self._agents[name] = agent
        logger.debug("Registered agent with orchestrator", agent=name)

    def unregister_agent(self, name: str) -> None:
        """Remove an agent from the orchestrator registry."""
        self._agents.pop(name, None)
        logger.debug("Unregistered agent", agent=name)

    def get_agent(self, name: str) -> object:
        if name not in self._agents:
            raise KeyError(f"Agent '{name}' not registered")
        return self._agents[name]

    def list_agents(self) -> List[str]:
        return sorted(self._agents)

    def _build_messages(self, prompt: str | Message | Sequence[Message]) -> List[Message]:
        if isinstance(prompt, list):
            return list(prompt)
        if isinstance(prompt, Message):
            return [prompt]
        return [Message("user", [str(prompt)])]

    def _participants(self, names: Sequence[str], context: Mapping[str, Any] | None) -> list[object]:
        from ..agents.base import SpecialistAgent

        agents = [self.get_agent(name) for name in names]
        if context is None:
            return agents
        return [_ContextBoundAgent(agent, context) if isinstance(agent, SpecialistAgent) else agent for agent in agents]

    async def run_sequential(
        self,
        agent_names: Sequence[str],
        prompt: str | Message | Sequence[Message],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> WorkflowResult:
        """Execute agents sequentially and return their aggregated output."""
        agents = self._participants(agent_names, context)
        if not agents:
            raise ValueError("At least one agent must be provided for sequential workflows")

        builder = SequentialBuilder(participants=agents)
        workflow = builder.build()
        events = await workflow.run(self._build_messages(prompt))
        messages = self._extract_output_messages(events)
        return WorkflowResult(messages=messages)

    async def run_concurrent(
        self,
        agent_names: Sequence[str],
        prompt: str | Message | Sequence[Message],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> WorkflowResult:
        """Execute agents concurrently (fan-out) and gather outputs."""
        agents = self._participants(agent_names, context)
        if len(agents) < 2:
            raise ValueError("Concurrent workflows require at least two agents")

        builder = ConcurrentBuilder(participants=agents)
        workflow = builder.build()
        events = await workflow.run(self._build_messages(prompt))
        messages = self._extract_output_messages(events)
        return WorkflowResult(messages=messages)

    @staticmethod
    def _extract_output_messages(events: Iterable[object]) -> List[Message]:
        """Collect output messages; a workflow ``failed`` event is raised, never swallowed."""
        collected: List[Message] = []
        for event in events:
            event_type = getattr(event, "type", None)
            if event_type == "failed":
                details = getattr(event, "details", None) or getattr(event, "data", None)
                raise WorkflowExecutionError(f"Workflow failed: {details}")
            if event_type == "output":
                data = getattr(event, "data", None)
                items = data if isinstance(data, (list, tuple)) else [data]
                for item in items:
                    if isinstance(item, Message):
                        collected.append(item)
                    elif isinstance(item, AgentResponse):
                        collected.extend(message for message in item.messages if isinstance(message, Message))
        return collected
