"""Closed catalog of evaluator families; unverified and preview scores are not silently gated."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class EvaluatorSpec:
    name: str
    tier: Literal["ga", "unlabeled", "preview", "blocked"]
    requires: tuple[str, ...] = ()


EVALUATORS = (
    EvaluatorSpec("relevance", "ga", ("query", "response")),
    EvaluatorSpec("coherence", "ga", ("response",)),
    EvaluatorSpec("retrieval", "ga", ("query", "context")),
    EvaluatorSpec("tool_call_accuracy", "unlabeled", ("tool_events", "reference")),
    EvaluatorSpec("tool_input_accuracy", "unlabeled", ("tool_events", "reference")),
    EvaluatorSpec("tool_output_utilization", "unlabeled", ("tool_events", "response")),
    EvaluatorSpec("tool_call_success", "unlabeled", ("tool_events",)),
    EvaluatorSpec("groundedness", "unlabeled", ("response", "context")),
    EvaluatorSpec("tool_selection", "unlabeled", ("tool_events", "reference")),
    EvaluatorSpec("task_completion", "preview", ("query", "response")),
    EvaluatorSpec("quality_grader", "blocked"),
)
