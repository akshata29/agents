"""Microsoft Agent Framework (GA) integration utilities for the Deep Research app.

There is exactly one execution engine: the GA ``WorkflowBuilder`` graph in
``app.maf_workflow`` (plus the ``agent_framework.orchestrations`` builders wrapped by
:class:`ResearchOrchestrator`). The retired declarative YAML engine and the unused MCP stub
no longer exist.
"""

from .settings import Settings  # noqa: F401
from .registry import AgentRegistry  # noqa: F401
from .observability import ObservabilityService, init_observability  # noqa: F401
from .orchestrator import ExecutionContext, OrchestrationError, ResearchOrchestrator  # noqa: F401

__all__ = [
    "Settings",
    "AgentRegistry",
    "ObservabilityService",
    "init_observability",
    "ResearchOrchestrator",
    "OrchestrationError",
    "ExecutionContext",
]
