"""
Security middleware for Microsoft Agent Framework (GA).

GA middleware contract (``agent_framework``):
* ``AgentMiddleware.process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]])``
  - ``call_next()`` takes NO arguments and returns nothing (pre-GA: ``next(context)``).
  - all data flows through ``context`` (``context.messages``, ``context.metadata``, ``context.result``).
  - to block, do not call ``call_next()``: set ``context.result`` and raise ``MiddlewareTermination``.
"""

import logging
from typing import Awaitable, Callable, Optional, Sequence

from agent_framework import (
    AgentContext,
    AgentMiddleware,
    AgentResponse,
    AgentResponseUpdate,
    Message,
    MiddlewareTermination,
    ResponseStream,
)

logger = logging.getLogger(__name__)

DEFAULT_BLOCKED_TERMS = ("password", "secret", "credentials", "hack", "exploit", "token")
BLOCKED_MESSAGE = "Request blocked by security policy."


def _blocked_result(context: AgentContext, text: str):
    """Build a result in the shape the caller asked for (stream vs non-stream)."""
    response = AgentResponse(messages=[Message("assistant", [text])])
    if not context.stream:
        return response

    async def _updates():
        yield AgentResponseUpdate(contents=response.messages[0].contents, role="assistant")

    return ResponseStream(_updates(), finalizer=AgentResponse.from_updates)


class SecurityAgentMiddleware(AgentMiddleware):
    """Agent-level security middleware that validates every request before it reaches the model."""

    def __init__(self, blocked_terms: Optional[Sequence[str]] = None) -> None:
        super().__init__()
        self.blocked_terms = [t.lower() for t in (blocked_terms or DEFAULT_BLOCKED_TERMS)]

    async def process(self, context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None:
        """Validate the last user message; block (terminate) on a blocked term."""
        last_message = context.messages[-1] if context.messages else None
        query = (last_message.text or "").lower() if last_message else ""

        for term in self.blocked_terms:
            if term in query:
                logger.warning("security_middleware.blocked term=%s", term)
                context.metadata["security_violation"] = term
                result = _blocked_result(context, BLOCKED_MESSAGE)
                context.result = result
                raise MiddlewareTermination("blocked by security middleware", result=result)

        context.metadata["security_validated"] = True
        await call_next()
