"""
Performance monitoring middleware for Microsoft Agent Framework (GA).

GA contract: ``async def mw(context: AgentContext, call_next: Callable[[], Awaitable[None]]) -> None``;
``@agent_middleware`` marks it as agent-level middleware (pre-GA: ``AgentRunContext`` / ``next(context)``).
"""

import logging
import time
from typing import Awaitable, Callable

from agent_framework import AgentContext, agent_middleware

logger = logging.getLogger(__name__)


@agent_middleware
async def performance_monitor_middleware(
    context: AgentContext,
    call_next: Callable[[], Awaitable[None]],
) -> None:
    """Agent-level performance monitoring for all runs."""
    start = time.perf_counter()
    context.metadata["start_time"] = time.time()
    try:
        await call_next()
    finally:
        duration = time.perf_counter() - start
        context.metadata["execution_time"] = duration
        context.metadata["end_time"] = time.time()
        logger.info(
            "performance_monitor agent=%s stream=%s duration_s=%.3f",
            getattr(context.agent, "name", None),
            context.stream,
            duration,
        )
