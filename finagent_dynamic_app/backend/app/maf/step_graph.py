"""Checkpointed MAF graph for one explicitly approved specialist step."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from agent_framework import AgentResponse, AgentSession, Executor, Message, handler
from agent_framework.orchestrations import SequentialBuilder

from accelerator_common.persistence.checkpoint_store import CosmosCheckpointStorage
from accelerator_common.hitl.session_checkpoint import restore_native_session, save_native_session


class _ApprovedSpecialist(Executor):
    def __init__(
        self,
        specialist: Any,
        context: Mapping[str, Any],
        session_id: str,
        storage: CosmosCheckpointStorage,
    ) -> None:
        super().__init__(id="approved-specialist")
        self.specialist = specialist
        self.context = deepcopy(dict(context))
        if storage.agent_session is None or storage.agent_session.session_id != session_id:
            raise ValueError("Specialist AgentSession does not match its checkpoint")
        self.agent_session = storage.agent_session
        self.storage = storage

    async def on_checkpoint_save(self) -> dict[str, Any]:
        return save_native_session(self.agent_session)

    async def on_checkpoint_restore(self, state: dict[str, Any]) -> None:
        self.agent_session = restore_native_session(state, self.agent_session)
        self.storage.agent_session = self.agent_session

    @handler(input=list[Message], workflow_output=AgentResponse)
    async def handle(self, messages, ctx):
        self.storage.ensure_healthy()
        if not messages or not messages[-1].text:
            raise ValueError("Approved specialist task is empty")
        if (
            self.storage.agent_session is None
            or self.storage.agent_session.session_id != self.agent_session.session_id
        ):
            raise ValueError("Specialist AgentSession does not match its checkpoint")
        from ..agents.base import SpecialistAgent

        if isinstance(self.specialist, SpecialistAgent):
            response = await self.specialist.run(
                messages[-1],
                session=self.agent_session,
                ticker=self.context.get("ticker"),
                context=deepcopy(self.context),
                session_id=self.agent_session.session_id,
            )
            result = response.messages[-1].text if response.messages else ""
        else:
            result = await self.specialist.process(
                messages[-1].text, deepcopy(self.context), session_id=self.agent_session.session_id
            )
        self.storage.ensure_healthy()
        if not isinstance(result, str) or not result.strip():
            raise RuntimeError("Approved specialist returned no output")
        await ctx.yield_output(AgentResponse(messages=[Message("assistant", [result])]))


async def run_approved_step(
    specialist: Any,
    task: str,
    context: Mapping[str, Any],
    *,
    session_id: str,
    storage: CosmosCheckpointStorage,
) -> str:
    """Run only the reviewed specialist, preserving its structured context."""
    if any(str(tool).startswith("iq_") for tool in context.get("planned_tools", [])):
        raise ValueError("IQ retrieval must remain outside checkpointed specialist sessions")
    executor = _ApprovedSpecialist(specialist, context, session_id, storage)
    workflow = SequentialBuilder(
        name="finagent-approved-step-v1",
        participants=[executor],
        checkpoint_storage=storage,
    ).build()
    result = await workflow.run(task)
    storage.ensure_healthy()
    outputs = result.get_outputs()
    if len(outputs) != 1 or not isinstance(outputs[0], AgentResponse) or not outputs[0].text:
        raise RuntimeError("Approved specialist workflow returned no output")
    return outputs[0].text
