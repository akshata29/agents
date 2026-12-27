"""
Group Chat Orchestration Pattern - Microsoft Agent Framework (GA)

Pattern Architecture: Writer ⟷ Reviewer ⟷ Moderator (iterative maker-checker conversation)

Key Characteristics:
- Iterative maker-checker loop: the Writer drafts, the Reviewer critiques, the Moderator decides
- Transparent, auditable conversation - every message lands in one shared thread
- Deterministic turn-taking and termination logic owned by the application

GA IMPLEMENTATION (agent-framework-orchestrations):
1. ``GroupChatBuilder(participants=[...], selection_func=..., termination_condition=..., max_rounds=...)``
   replaces the hand-rolled ``Executor`` manager that was wired up through a custom ``WorkflowBuilder`` start executor.
2. ``selection_func(state: GroupChatState) -> str`` returns the NEXT speaker's name
   (``state.current_round`` / ``state.participants`` / ``state.conversation``).
3. ``termination_condition(conversation: list[Message]) -> bool`` ends the chat early.
4. The workflow output is the final message only; ``intermediate_output_from="all"`` surfaces every participant
   turn as ``event.type == "intermediate"`` so the whole maker-checker conversation is captured.
"""

import asyncio
from typing import Callable, List, Optional

from agent_framework import Message
from agent_framework.orchestrations import GroupChatBuilder, GroupChatState

from common.agents import AgentFactory
from common.workflow_utils import collect_contributions, forward_to_callback, to_api_records

DEFAULT_TASK = (
    "Create a compelling marketing strategy for a new AI-powered personal finance app that helps "
    "millennials automate their savings and investment decisions."
)

SPEAKER_ORDER = ("Writer", "Reviewer", "Moderator")
CONCLUDE_TOKEN = "DECISION: CONCLUDE"

_REVIEWER_PROTOCOL = (
    "\n\nReview the Writer's latest draft. Give specific feedback and end your message with exactly one "
    "line: 'VERDICT: APPROVED' when it is ready, otherwise 'VERDICT: REVISE'."
)
_MODERATOR_PROTOCOL = (
    "\n\nAfter the Reviewer speaks, decide whether to continue iterating or conclude. Give your reasoning "
    "briefly and end your message with exactly one line: 'DECISION: CONCLUDE' or 'DECISION: CONTINUE'. "
    "Choose CONCLUDE once the Reviewer has approved."
)


def select_next_speaker(state: GroupChatState) -> str:
    """Round-robin maker-checker order: Writer → Reviewer → Moderator → Writer ..."""
    names = [name for name in SPEAKER_ORDER if name in state.participants] or list(state.participants)
    return names[state.current_round % len(names)]


def moderator_concluded(conversation: List[Message]) -> bool:
    """Terminate once the Moderator's message carries the conclude decision."""
    if not conversation:
        return False
    last = conversation[-1]
    return last.author_name == "Moderator" and CONCLUDE_TOKEN in (last.text or "").upper()


def build_group_chat_workflow(factory: AgentFactory, max_iterations: int = 3):
    """Assemble the GA group-chat workflow (exposed for tests)."""
    writer = factory.create_writer_agent()
    reviewer = factory.create_agent(
        "Reviewer",
        "You are a meticulous quality reviewer and editor. Evaluate accuracy, clarity and completeness "
        "and give specific, actionable feedback." + _REVIEWER_PROTOCOL,
    )
    moderator = factory.create_agent(
        "Moderator",
        "You are a conversation moderator and facilitator. Keep the discussion focused, summarize key "
        "points and drive toward a decision." + _MODERATOR_PROTOCOL,
    )
    return GroupChatBuilder(
        participants=[writer, reviewer, moderator],
        selection_func=select_next_speaker,
        termination_condition=moderator_concluded,
        max_rounds=len(SPEAKER_ORDER) * max_iterations,
        # GA default output is only the final message; surface every participant turn instead.
        intermediate_output_from="all",
    ).build()


async def run_group_chat_orchestration(
    task: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
    max_iterations: int = 3,
) -> list:
    """
    Execute the Group Chat orchestration pattern.

    Returns:
        The conversation as ``[{"agent", "input", "output", "timestamp"}, ...]`` (assistant turns).
    """
    task = task or DEFAULT_TASK
    factory = factory or AgentFactory()

    print("=" * 80)
    print("GROUP CHAT ORCHESTRATION PATTERN")
    print("=" * 80)
    print(f"Task: {task}\n")

    workflow = build_group_chat_workflow(factory, max_iterations=max_iterations)
    print("✓ Group chat workflow configured with maker-checker loops\n")

    contributions = await collect_contributions(
        workflow,
        task,
        event_types=("intermediate",),
        on_contribution=forward_to_callback(agent_callback, task, chained=True),
    )

    print("\n" + "=" * 80)
    print("GROUP CHAT ORCHESTRATION RESULTS")
    print("=" * 80)
    for index, item in enumerate(contributions, 1):
        print(f"\n{index:02d}. [{item.agent.upper()}]\n{'-' * 40}\n{item.text}")
    print("\nGroup chat orchestration completed!")

    return to_api_records(contributions, task, chained=True, include_user=False)


async def main() -> None:
    """Standalone execution."""
    await run_group_chat_orchestration()


if __name__ == "__main__":
    asyncio.run(main())
