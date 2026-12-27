"""
Function (tool) logging middleware for Microsoft Agent Framework (GA).

GA contract: ``async def mw(context: FunctionInvocationContext, call_next) -> None`` marked with
``@function_middleware``. ``context.function`` is the ``FunctionTool`` and ``context.arguments`` the
validated arguments. An ordinary exception is converted by the framework into a tool-error result;
``MiddlewareTermination`` stops the function-invocation loop.
"""

import logging
from typing import Awaitable, Callable

from agent_framework import FunctionInvocationContext, function_middleware

logger = logging.getLogger(__name__)


def _argument_names(arguments) -> list:
    """Argument NAMES only - values may carry user data and are never logged."""
    try:
        if hasattr(arguments, "model_dump"):
            return sorted(arguments.model_dump().keys())
        return sorted(dict(arguments).keys())
    except Exception:  # pragma: no cover - defensive
        return []


@function_middleware
async def function_logging_middleware(
    context: FunctionInvocationContext,
    call_next: Callable[[], Awaitable[None]],
) -> None:
    """Function middleware that logs every tool call (name + argument names, outcome)."""
    function_name = context.function.name
    logger.info("function_call.start name=%s args=%s", function_name, _argument_names(context.arguments))
    try:
        await call_next()
        logger.info("function_call.ok name=%s", function_name)
    except Exception as exc:
        logger.warning("function_call.failed name=%s error=%s", function_name, type(exc).__name__)
        raise
