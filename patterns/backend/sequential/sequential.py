"""
Sequential Orchestration Pattern - Microsoft Agent Framework (GA) Implementation

OVERVIEW:
Agents execute in a defined order and each agent builds on the previous agent's output.

PATTERN FLOW:
Planner → Researcher → Writer → Reviewer

WHEN TO USE:
✅ Multi-step processes requiring specific execution order
✅ Data workflows where each stage adds critical information
✅ Tasks requiring gradual refinement (drafting → reviewing → polishing)

AVOID WHEN:
❌ Stages can run independently in parallel
❌ A single agent can handle the entire task
❌ You need dynamic collaboration or iteration

GA IMPLEMENTATION (agent-framework-orchestrations):
1. ``AgentFactory`` builds GA ``Agent`` objects on the shared APIM/Foundry chat client
2. ``SequentialBuilder(participants=[...], output_from="all").build()`` (constructor args; the
   pre-GA ``.participants([...])`` fluent call is gone and the builder lives in
   ``agent_framework.orchestrations``)
3. ``workflow.run(task, stream=True)`` (replaces ``run_stream``)
4. Events are discriminated by ``event.type`` (``"output"``, ``"intermediate"``, ``"failed"`` ...)
5. ``output_from="all"`` makes every participant surface as an ``output`` event, so each agent's
   contribution is visible (the GA default surfaces only the last participant)
"""

import asyncio
from typing import Callable, Optional

from agent_framework.orchestrations import SequentialBuilder

from common.agents import AgentFactory
from common.workflow_utils import collect_contributions, forward_to_callback, to_api_records

DEFAULT_TASK = (
    "Create a comprehensive business plan for a sustainable urban farming startup that "
    "specializes in vertical hydroponic systems for apartment dwellers."
)


async def run_sequential_orchestration(
    task: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
) -> list:
    """
    Execute the Sequential orchestration pattern.

    Args:
        task: The business task to process through the workflow (default: a business-plan task).
        agent_callback: Optional ``(agent, input, output)`` callback for real-time UI updates.
        factory: Optional pre-built :class:`AgentFactory` (tests); defaults to environment config.

    Returns:
        ``[{"agent", "input", "output", "timestamp"}, ...]`` - one record per agent in order.

    Raises:
        ValueError: when no Foundry/APIM configuration is present.
        WorkflowFailedError: when the workflow emits a ``failed`` event.
    """
    task = task or DEFAULT_TASK
    factory = factory or AgentFactory()

    print("=" * 80)
    print("SEQUENTIAL ORCHESTRATION PATTERN")
    print("=" * 80)
    print(f"Task: {task}\n")

    planner = factory.create_planner_agent()  # 🎯 Strategic thinking & task breakdown
    researcher = factory.create_researcher_agent()  # 🔍 Information gathering & analysis
    writer = factory.create_writer_agent()  # ✍️  Content creation & synthesis
    reviewer = factory.create_reviewer_agent()  # ✅ Quality assurance & feedback

    # Order matters: each agent sees the whole conversation so far and appends its contribution.
    workflow = SequentialBuilder(
        participants=[planner, researcher, writer, reviewer],
        output_from="all",
    ).build()
    print("✓ Sequential workflow configured: Planner → Researcher → Writer → Reviewer\n")

    contributions = await collect_contributions(
        workflow,
        task,
        event_types=("output",),
        on_contribution=forward_to_callback(agent_callback, task, chained=True),
    )

    print("\n" + "=" * 80)
    print("SEQUENTIAL ORCHESTRATION RESULTS")
    print("=" * 80)
    for index, item in enumerate(contributions, 1):
        print(f"\n{index:02d}. [{item.agent.upper()}]\n{'-' * 40}\n{item.text}")
    print("\nSequential orchestration completed!")

    return to_api_records(contributions, task, chained=True)


async def main() -> None:
    """Standalone execution."""
    await run_sequential_orchestration()


if __name__ == "__main__":
    asyncio.run(main())
