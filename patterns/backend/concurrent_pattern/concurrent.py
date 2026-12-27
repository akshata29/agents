"""
Concurrent Orchestration Pattern - Microsoft Agent Framework (GA)

Pattern Architecture: Summarizer ⟺ ProsCons ⟺ RiskAssessor (parallel execution)

Key Characteristics:
- Agents execute simultaneously without dependencies
- Each agent provides specialised analysis (summary, pros/cons, risk assessment)
- Ideal for multi-perspective decision-making and ensemble reasoning

GA IMPLEMENTATION (agent-framework-orchestrations):
1. ``ConcurrentBuilder(participants=[...], intermediate_output_from="all").build()``
   (constructor args; builder moved from ``agent_framework`` to ``agent_framework.orchestrations``)
2. ``workflow.run(task, stream=True)`` yields ``WorkflowEvent``; GA default output is ONE aggregated
   ``AgentResponse``. ``intermediate_output_from="all"`` additionally surfaces every participant's own
   response as ``event.type == "intermediate"``, which is what gives per-agent attribution.
3. Each participant's response is read from the ``intermediate`` events (real-time, per agent).
"""

import asyncio
from typing import Callable, Optional

from agent_framework.orchestrations import ConcurrentBuilder

from common.agents import AgentFactory
from common.workflow_utils import collect_contributions, forward_to_callback, to_api_records

DEFAULT_TASK = (
    "Evaluate the feasibility and implications of implementing a 4-day work week policy in a "
    "mid-size technology company with 200 employees."
)


async def run_concurrent_orchestration(
    task: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
) -> list:
    """
    Execute the Concurrent orchestration pattern.

    Returns:
        ``[{"agent", "input", "output", "timestamp"}, ...]`` - one record per participating agent
        (Summarizer, ProsCons, RiskAssessor), in completion order.
    """
    task = task or DEFAULT_TASK
    factory = factory or AgentFactory()

    print("=" * 80)
    print("CONCURRENT ORCHESTRATION PATTERN")
    print("=" * 80)
    print(f"Task: {task}\n")

    summarizer = factory.create_summarizer_agent()  # 📊 Executive summary & key insights
    pros_cons = factory.create_pros_cons_agent()  # ⚖️  Balanced pros/cons analysis
    risk_assessor = factory.create_risk_assessor_agent()  # 🚨 Risk identification & mitigation

    workflow = ConcurrentBuilder(
        participants=[summarizer, pros_cons, risk_assessor],
        intermediate_output_from="all",
    ).build()
    print("✓ Concurrent workflow configured: all agents execute in parallel\n")

    contributions = await collect_contributions(
        workflow,
        task,
        event_types=("intermediate",),
        on_contribution=forward_to_callback(agent_callback, task),
    )

    print("\n" + "=" * 80)
    print("CONCURRENT ORCHESTRATION RESULTS")
    print("=" * 80)
    for item in contributions:
        print(f"\n📊 {item.agent.upper()} ANALYSIS\n{'-' * 60}\n{item.text}\n")
    print("Concurrent orchestration completed!")

    return to_api_records(contributions, task)


async def main() -> None:
    """Standalone execution."""
    await run_concurrent_orchestration()


if __name__ == "__main__":
    asyncio.run(main())
