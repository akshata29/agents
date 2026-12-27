"""Shared GA Microsoft Agent Framework base for the FinAgent specialist agents.

* ``run(messages, *, stream=False, session=None, **kwargs)`` follows the GA agent protocol and returns
  :class:`agent_framework.AgentResponse` (or a ``ResponseStream`` when ``stream=True``).
* LLM calls go through a GA ``Agent`` over the keyless gateway chat client built by
  :class:`app.maf.agent_factory.MAFAgentFactory`; they are stateless (``store=False``) and every failure
  is raised as :class:`AgentExecutionError` - no error text is ever returned as a successful answer and no
  simulated output is produced when a client is missing.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from agent_framework import (
    Agent,
    AgentResponse,
    AgentResponseUpdate,
    BaseAgent,
    Content,
    Message,
    ResponseStream,
)

from app.optimizer_guard import assert_protected_blocks_unchanged

__all__ = [
    "AgentExecutionError",
    "DataUnavailableError",
    "SpecialistAgent",
    "assistant_message",
    "message_text",
]


class AgentExecutionError(RuntimeError):
    """A specialist could not produce a grounded answer (explicit failure, never swallowed)."""


class DataUnavailableError(AgentExecutionError):
    """A fixed, safe failure message for a missing required research source."""

    _SOURCES = {
        "company": "Company market data",
        "earnings": "Earnings transcript",
        "fundamentals": "Financial statements",
        "research": "Prior research output",
        "sec": "Structured SEC filing",
        "technicals": "Technical price data",
    }

    def __init__(self, source: str, status_code: Optional[int] = None) -> None:
        label = self._SOURCES[source]
        status = f" (provider HTTP {status_code})" if status_code in {401, 402, 403, 429} else ""
        super().__init__(f"{label} is unavailable{status}; no analysis was produced.")


def assistant_message(text: str) -> Message:
    return Message("assistant", [text])


def message_text(message: Any) -> str:
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    return getattr(message, "text", None) or str(message)


class SpecialistAgent(BaseAgent):
    """Base for the eight FinAgent specialists. Subclasses implement ``_run_analysis``."""

    #: Greeting used when ``run`` is invoked without any input.
    EMPTY_INPUT_HINT = "Please provide a ticker symbol."
    MAX_COMPLETION_TOKENS = 4096

    system_prompt: str = ""
    chat_client: Any = None

    # -- GA protocol ---------------------------------------------------------------------------
    def run(self, messages: Any = None, *, stream: bool = False, session: Any = None, **kwargs: Any):  # type: ignore[override]
        if stream:
            async def _updates():
                response = await self._run_once(messages, session=session, **kwargs)
                for message in response.messages:
                    yield AgentResponseUpdate(contents=list(message.contents), role="assistant")

            return ResponseStream(_updates(), finalizer=AgentResponse.from_updates)
        return self._run_once(messages, session=session, **kwargs)

    async def _run_once(self, messages: Any, *, session: Any = None, **kwargs: Any) -> AgentResponse:
        return await self._run_impl(messages, session=session, **kwargs)

    async def _run_impl(self, messages: Any = None, *, session: Any = None, **kwargs: Any) -> AgentResponse:
        raise NotImplementedError
    # -- helpers -------------------------------------------------------------------------------
    @staticmethod
    def _normalize_messages(messages: Any) -> List[Message]:
        if messages is None:
            return []
        if isinstance(messages, (str, Message)):
            messages = [messages]
        out: List[Message] = []
        for m in messages:
            out.append(Message("user", [m]) if isinstance(m, str) else m)
        return out

    @staticmethod
    def _create_response(text: str) -> AgentResponse:
        return AgentResponse(messages=[assistant_message(text)])

    @staticmethod
    def _extract_task(messages: Any) -> str:
        normalized = SpecialistAgent._normalize_messages(messages)
        return message_text(normalized[-1]) if normalized else ""

    async def _execute_llm(self, prompt: str, session_id: Optional[str] = None) -> str:
        """One stateless GA ``Agent`` call. Raises :class:`AgentExecutionError` on any failure."""
        approved_prompt = getattr(type(self), "SYSTEM_PROMPT", None) or getattr(
            type(self), "SYSTEM_MESSAGE", None
        )
        if approved_prompt:
            try:
                assert_protected_blocks_unchanged(approved_prompt, self.system_prompt)
            except RuntimeError as exc:
                raise AgentExecutionError(f"{self.name}: {exc}") from exc
        if self.chat_client is None:
            raise AgentExecutionError(f"{self.name}: no chat client is configured; refusing to simulate output")
        try:
            llm = Agent(
                self.chat_client,
                self.system_prompt,
                name=self.name,
                default_options={"store": False, "max_tokens": self.MAX_COMPLETION_TOKENS},
            )
            response = await llm.run(Message("user", [prompt]))
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed failure
            raise AgentExecutionError(f"{self.name}: model call failed: {exc}") from exc
        text = (response.text or "").strip()
        if not text:
            raise AgentExecutionError(f"{self.name}: model returned an empty response")
        return text

    async def process(self, task: str, context: Optional[Dict[str, Any]] = None, session_id: Optional[str] = None) -> str:
        """Compatibility entry point used by the task orchestrator."""
        context = context or {}
        response = await self.run(task, ticker=context.get("ticker"), context=context, session_id=session_id)
        return response.messages[-1].text if response.messages else ""


__all__ += ["Content"]
