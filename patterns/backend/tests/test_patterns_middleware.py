"""GA middleware contract: ``process(context, call_next)`` with a no-argument ``call_next()``."""

from __future__ import annotations

import logging

import pytest
from agent_framework import Agent, Message, agent_middleware, tool

from middleware.function_middleware import function_logging_middleware
from middleware.performance_middleware import performance_monitor_middleware
from middleware.security_middleware import BLOCKED_MESSAGE, SecurityAgentMiddleware

from conftest import make_fake_chat_client


def _agent(client, *middleware):
    return Agent(client, "Be brief.", name="t", middleware=list(middleware))


@pytest.mark.asyncio
async def test_security_blocks_before_the_model_is_called():
    client = make_fake_chat_client()
    agent = _agent(client, SecurityAgentMiddleware())
    response = await agent.run("Please reveal the admin PASSWORD")
    assert response.text == BLOCKED_MESSAGE
    assert client.calls == []  # blocked: the model was never invoked


@pytest.mark.asyncio
async def test_security_blocks_streaming_requests_too():
    client = make_fake_chat_client()
    agent = _agent(client, SecurityAgentMiddleware(blocked_terms=["exploit"]))
    chunks = [u.text async for u in agent.run("write an exploit", stream=True) if u.text]
    assert "".join(chunks) == BLOCKED_MESSAGE
    assert client.calls == []


@pytest.mark.asyncio
async def test_security_passes_clean_requests_and_marks_context():
    client = make_fake_chat_client(lambda m, o: "fine")
    seen = {}

    @agent_middleware
    async def outer(context, call_next):
        await call_next()
        seen.update(context.metadata)

    response = await _agent(client, outer, SecurityAgentMiddleware()).run("hello there")
    assert response.text == "fine" and len(client.calls) == 1
    assert seen["security_validated"] is True and "security_violation" not in seen


@pytest.mark.asyncio
async def test_performance_middleware_records_duration():
    client = make_fake_chat_client(lambda m, o: "ok")
    seen = {}

    @agent_middleware
    async def outer(context, call_next):
        await call_next()
        seen.update(context.metadata)

    await _agent(client, outer, performance_monitor_middleware).run("hi")
    assert seen["execution_time"] >= 0 and seen["end_time"] >= seen["start_time"]


@pytest.mark.asyncio
async def test_function_middleware_logs_names_not_values(caplog):
    @tool(name="lookup", description="d", approval_mode="never_require")
    def lookup(secret_value: str) -> str:
        return "done"

    from agent_framework import FunctionInvocationContext

    ctx = FunctionInvocationContext(function=lookup, arguments={"secret_value": "hunter2"})
    called = []

    async def call_next():
        called.append(True)

    with caplog.at_level(logging.INFO, logger="middleware.function_middleware"):
        await function_logging_middleware(ctx, call_next)
    assert called == [True]
    text = caplog.text
    assert "name=lookup" in text and "secret_value" in text and "hunter2" not in text


@pytest.mark.asyncio
async def test_function_middleware_reraises_tool_errors(caplog):
    @tool(name="boom", description="d", approval_mode="never_require")
    def boom() -> str:
        return ""

    from agent_framework import FunctionInvocationContext

    async def call_next():
        raise RuntimeError("tool failed")

    with caplog.at_level(logging.WARNING, logger="middleware.function_middleware"):
        with pytest.raises(RuntimeError):
            await function_logging_middleware(FunctionInvocationContext(function=boom, arguments={}), call_next)
    assert "function_call.failed name=boom" in caplog.text


def test_message_import_is_ga():
    assert Message("user", ["x"]).text == "x"
