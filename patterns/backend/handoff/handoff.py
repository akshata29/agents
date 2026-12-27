"""
Handoff Orchestration Pattern - Microsoft Agent Framework (GA)

Pattern Architecture: Router → dynamic specialist selection (Status, Returns, Support)

Key Characteristics:
- Dynamic, model-driven routing: the Router hands control to the right specialist
- Clear ownership transfer: after the handoff the specialist owns the conversation
- Guard conditions: the app decides when the handoff conversation is finished

GA IMPLEMENTATION (agent-framework-orchestrations):
1. ``HandoffBuilder(participants=[...], termination_condition=...)`` replaces the hand-rolled
   ``HandoffManager`` executor. Participants must be GA ``Agent`` instances (the builder clones them
   and injects one ``handoff_to_<AgentName>`` tool per allowed target).
2. ``.with_start_agent(router)`` and ``.add_handoff(source, [targets], description=...)`` define the
   topology (here: Router → each specialist; specialists have no onward handoffs).
3. By default a handoff workflow waits for the next USER turn after an agent answers
   (``event.type == "request_info"``). ``termination_condition(conversation)`` ends the run once a
   specialist has answered, which is the single-turn behaviour of this pattern.
4. Every participant surfaces as an ``output`` event (``AgentResponseUpdate`` while streaming).
"""

import asyncio
from typing import Callable, List, Optional

from agent_framework import Message
from agent_framework.orchestrations import HandoffBuilder

from common.agents import AgentFactory
from common.workflow_utils import Contribution, collect_contributions, forward_to_callback, to_api_records

DEFAULT_TASK = (
    "I ordered a laptop three days ago and haven't received any shipping confirmation. Can you help "
    "me track my order and let me know when I can expect delivery?"
)

SPECIALISTS = ("StatusAgent", "ReturnsAgent", "SupportAgent")

_ROUTER_PROTOCOL = (
    "\n\nYou do NOT answer the customer yourself. Immediately hand off to exactly one specialist using "
    "the matching handoff tool: StatusAgent (orders, tracking, delivery), ReturnsAgent (returns, "
    "exchanges, refunds, damaged goods) or SupportAgent (technical problems, troubleshooting)."
)


def specialist_answered(conversation: List[Message]) -> bool:
    """Terminate once a specialist (not the Router) has produced a text answer."""
    for message in reversed(conversation):
        if message.role == "assistant" and (message.text or "").strip():
            return message.author_name in SPECIALISTS
    return False


def build_handoff_workflow(factory: AgentFactory):
    """Assemble the GA handoff workflow (exposed for tests)."""
    # HandoffBuilder clones its participants and short-circuits tool calls, so every participant must be
    # created with require_per_service_call_history_persistence=True (build() raises otherwise).
    factory = factory.derive(require_per_service_call_history_persistence=True)
    router = factory.create_agent(
        "Router",
        "You are an intelligent request router and coordinator for customer requests." + _ROUTER_PROTOCOL,
    )
    status = factory.create_status_agent()
    returns = factory.create_returns_agent()
    support = factory.create_support_agent()

    return (
        HandoffBuilder(
            participants=[router, status, returns, support],
            termination_condition=specialist_answered,
        )
        .with_start_agent(router)
        .add_handoff(router, [status], description="Order status, tracking, delivery and account inquiries")
        .add_handoff(router, [returns], description="Returns, exchanges, refunds and product issues")
        .add_handoff(router, [support], description="Technical problems, troubleshooting and how-to questions")
        .build()
    )


async def run_handoff_orchestration(
    task: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
) -> list:
    """
    Execute the Handoff orchestration pattern.

    Returns:
        ``[{"agent", "input", "output", "timestamp", "routing_info"}, ...]`` - the specialist's
        answer carries ``routing_info.current_handler`` (the specialist the Router selected).
    """
    task = task or DEFAULT_TASK
    factory = factory or AgentFactory()

    print("=" * 80)
    print("HANDOFF ORCHESTRATION PATTERN")
    print("=" * 80)
    print(f"Request: {task}\n")

    workflow = build_handoff_workflow(factory)
    print("✓ Handoff workflow configured with dynamic routing\n")

    contributions: List[Contribution] = await collect_contributions(
        workflow,
        task,
        event_types=("output",),
        on_contribution=forward_to_callback(agent_callback, task, chained=True),
    )

    print("\n" + "=" * 80)
    print("HANDOFF ORCHESTRATION RESULTS")
    print("=" * 80)
    for index, item in enumerate(contributions, 1):
        print(f"\n{index:02d}. [{item.agent.upper()}]\n{'-' * 40}\n{item.text}")

    records = to_api_records(contributions, task, chained=True)
    handler = next((r["agent"] for r in reversed(records) if r["agent"] in SPECIALISTS), None)
    for record in records:
        if record["agent"] == handler:
            record["routing_info"] = {"current_handler": handler, "conversation_length": len(records)}
    print("\nHandoff orchestration completed!")
    return records


async def main() -> None:
    """Standalone execution."""
    await run_handoff_orchestration()


if __name__ == "__main__":
    asyncio.run(main())
