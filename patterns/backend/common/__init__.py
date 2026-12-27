"""
Microsoft Agent Framework (GA) - Multi-Agent Orchestration Patterns
Common module providing the agent factory, GA tools and workflow helpers.
"""

from .agents import AgentFactory, calculate_metrics, generate_report

__all__ = [
    "AgentFactory",
    "calculate_metrics",
    "generate_report",
]
