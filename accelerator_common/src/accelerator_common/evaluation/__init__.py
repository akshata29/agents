"""Local-first evaluator selection for synthetic, approved evaluations."""

from .selector import EvaluationSelection, select_evaluators

__all__ = ["EvaluationSelection", "select_evaluators"]
