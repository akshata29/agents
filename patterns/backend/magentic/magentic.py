"""
Magentic Orchestration Pattern - Microsoft Agent Framework (GA)

Pattern Architecture: Planner → Researcher → Writer → Validator coordinated by a Magentic manager
(plan, progress ledger, delegation, replanning).

Key Characteristics:
- Open-ended problems with no predetermined solution path
- A manager agent builds a plan, tracks a progress ledger and chooses the next specialist each round
- Documented plan of approach (plan review optional) and bounded rounds / stalls / resets
- Real tools on specialists (GA ``@tool`` functions)

GA IMPLEMENTATION (agent-framework-orchestrations):
1. ``MagenticBuilder(participants=[...], manager_agent=<Agent>, max_round_count=, max_stall_count=,
   max_reset_count=)`` - constructor arguments replace ``.participants(...).with_standard_manager(...)``.
2. The pre-GA ``.on_event(callback, mode=MagenticCallbackMode)`` and ``Magentic*MessageEvent`` classes are
   gone. Orchestration progress is a normal ``WorkflowEvent``:
   ``event.type == "magentic_orchestrator"`` (``data`` is ``MagenticOrchestratorEvent``:
   ``plan_created`` / ``replanned`` / ``progress_ledger_updated``) and ``event.type == "group_chat"``
   (``GroupChatRequestSentEvent`` / ``GroupChatResponseReceivedEvent`` with ``participant_name``).
3. ``intermediate_output_from="all"`` surfaces each specialist's reply as ``event.type == "intermediate"``;
   the manager's final answer arrives as ``event.type == "output"`` from ``magentic_orchestrator``.
"""

import asyncio
from typing import Any, Callable, Dict, List, Optional

from agent_framework.orchestrations import MagenticBuilder

from common.agents import AgentFactory, calculate_metrics, generate_report
from common.workflow_utils import Contribution, collect_contributions, forward_to_callback, to_api_records

DEFAULT_TASK = (
    "Design and launch a comprehensive employee wellness program for a remote-first company with 150 "
    "employees across 12 countries, including mental health support, fitness initiatives, and "
    "work-life balance improvements."
)

ORCHESTRATOR_ID = "magentic_orchestrator"

_MANAGER_INSTRUCTIONS = (
    "You are the manager of a team of specialists (Planner, Researcher, Writer, Validator). Build a "
    "short plan, delegate one step at a time to the most suitable specialist, track progress and, once "
    "the request is satisfied, produce the final consolidated answer."
)


class TaskLedger:
    """Local progress tracking fed by orchestrator events (never calls a model)."""

    def __init__(self) -> None:
        self.tasks: List[Dict[str, Any]] = []
        self.current_phase = "planning"

    def add_task(self, task_id: str, description: str, assigned_to: Optional[str] = None) -> None:
        if not any(t["id"] == task_id for t in self.tasks):
            self.tasks.append({"id": task_id, "description": description, "assigned_to": assigned_to, "status": "pending"})
            print(f"📝 Task added: {task_id} - {description}")

    def complete_task(self, task_id: str, result: Optional[str] = None) -> None:
        for task in self.tasks:
            if task["id"] == task_id and task["status"] != "completed":
                task["status"] = "completed"
                task["result"] = result
                print(f"✅ Task completed: {task_id}")
                return

    @property
    def completed_tasks(self) -> List[Dict[str, Any]]:
        return [t for t in self.tasks if t["status"] == "completed"]

    def get_progress_summary(self) -> str:
        total, done = len(self.tasks), len(self.completed_tasks)
        return f"Progress: {done}/{total} tasks completed ({done / total * 100:.1f}%)" if total else "No tasks defined"

    def snapshot(self) -> Dict[str, Any]:
        return {
            "phase": self.current_phase,
            "summary": self.get_progress_summary(),
            "tasks": [{k: v for k, v in t.items() if k != "result"} for t in self.tasks],
        }

    def observe(self, event: Any) -> None:
        """Update the ledger from a raw ``WorkflowEvent``."""
        data = getattr(event, "data", None)
        if event.type == "magentic_orchestrator":
            kind = getattr(getattr(data, "event_type", None), "value", None)
            if kind in ("plan_created", "replanned"):
                self.current_phase = "planning"
                self.add_task("PLAN", "Create/refresh the plan of approach", "MagenticManager")
                self.complete_task("PLAN")
        elif event.type == "group_chat":
            name = getattr(data, "participant_name", None)
            if name is None:
                return
            task_id = f"STEP_{name.upper()}"
            if type(data).__name__ == "GroupChatRequestSentEvent":
                self.current_phase = name.lower()
                self.add_task(task_id, f"{name} contribution", name)
            else:
                self.add_task(task_id, f"{name} contribution", name)
                self.complete_task(task_id)


def build_magentic_workflow(factory: AgentFactory, max_round_count: int = 8):
    """Assemble the GA Magentic workflow (exposed for tests)."""
    planner = factory.create_planner_agent()  # 🎯 Strategic planning & task decomposition
    researcher = factory.create_researcher_agent(tools=[calculate_metrics])  # 🔍 Analysis with a real metrics tool
    writer = factory.create_writer_agent(tools=[generate_report])  # ✍️  Content synthesis & documentation
    validator = factory.create_validator_agent()  # ✅ Quality assurance & final approval
    manager = factory.create_agent("MagenticManager", _MANAGER_INSTRUCTIONS)

    return MagenticBuilder(
        participants=[planner, researcher, writer, validator],
        manager_agent=manager,
        max_round_count=max_round_count,  # Maximum collaboration rounds
        max_stall_count=3,  # Stall detection limit
        max_reset_count=2,  # Reset (replan) limit
        intermediate_output_from="all",
    ).build()


async def run_magentic_orchestration(
    task: Optional[str] = None,
    agent_callback: Optional[Callable[[str, str, str], None]] = None,
    factory: Optional[AgentFactory] = None,
    max_round_count: int = 8,
) -> list:
    """
    Execute the Magentic orchestration pattern.

    Returns:
        ``[{"agent", "input", "output", "timestamp"}, ...]`` - each specialist reply plus the manager's
        final answer (``agent == "MagenticManager"``); the final record carries ``task_ledger``.
    """
    task = task or DEFAULT_TASK
    factory = factory or AgentFactory()

    print("=" * 80)
    print("MAGENTIC ORCHESTRATION PATTERN")
    print("=" * 80)
    print(f"Project: {task}\n")

    ledger = TaskLedger()
    workflow = build_magentic_workflow(factory, max_round_count=max_round_count)
    print("✓ Magentic workflow configured with plan-driven collaboration\n")

    contributions: List[Contribution] = await collect_contributions(
        workflow,
        task,
        event_types=("intermediate", "output"),
        on_contribution=forward_to_callback(agent_callback, task),
        on_event=ledger.observe,
    )
    for item in contributions:
        if item.agent == ORCHESTRATOR_ID:
            item.agent = "MagenticManager"

    print("\n" + "=" * 80)
    print("MAGENTIC ORCHESTRATION RESULTS")
    print("=" * 80)
    print(f"\n📊 {ledger.get_progress_summary()}")
    for item in contributions:
        print(f"\n[{item.agent}]\n{item.text}")

    records = to_api_records(contributions, task)
    if records:
        records[-1]["task_ledger"] = ledger.snapshot()
    print("\nMagentic orchestration completed!")
    return records


async def main() -> None:
    """Standalone execution."""
    await run_magentic_orchestration()


if __name__ == "__main__":
    asyncio.run(main())
