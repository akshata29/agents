"""Select evaluators per conversation row, treating unknown tools as IQ-restricted."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from accelerator_common.iq.tool_registry import ToolClass, resolve_tool
from accelerator_common.settings.feature_flags import FeatureFlags

from .registry import EVALUATORS

RESTRICTED_CLASSES = frozenset({
    ToolClass.FOUNDRY_IQ, ToolClass.WEB_IQ, ToolClass.WORK_IQ,
    ToolClass.FABRIC_IQ, ToolClass.CODE_INTERPRETER, ToolClass.UNKNOWN,
})
RESTRICTED_EVALUATORS = frozenset({
    "tool_call_accuracy", "tool_input_accuracy", "tool_output_utilization",
    "tool_call_success", "groundedness", "tool_selection",
})


@dataclass(frozen=True)
class SelectedEvaluator:
    name: str
    tier: str
    gating: bool


@dataclass(frozen=True)
class EvaluationSelection:
    selected: tuple[SelectedEvaluator, ...]
    excluded: tuple[tuple[str, str], ...]
    substitutions: tuple[str, ...]
    tool_classes: tuple[ToolClass, ...]


def _tool_class(event: Mapping[str, Any]) -> ToolClass:
    name = str(event.get("name") or "")
    provider = str(event.get("provider") or "")
    direct = resolve_tool(name)
    if direct in RESTRICTED_CLASSES and direct != ToolClass.UNKNOWN:
        return direct
    if provider in {"foundry_iq", "web_iq", "work_iq", "fabric_iq"}:
        qualified = resolve_tool(f"{provider}.{name}")
        return qualified if qualified != ToolClass.UNKNOWN else ToolClass(provider)
    return direct


def select_evaluators(
    row: Mapping[str, Any],
    flags: FeatureFlags,
    *,
    iq_retrieval_canary_verified: bool = False,
) -> EvaluationSelection:
    """Choose from the closed registry; SDK-reported function/MCP types never relax policy."""
    events = row.get("tool_events") or []
    classes = {
        _tool_class(event) if isinstance(event, Mapping) else ToolClass.UNKNOWN
        for event in events
    }
    restricted = bool(classes & RESTRICTED_CLASSES)
    selected = []
    excluded = []
    for spec in EVALUATORS:
        if spec.tier == "blocked":
            excluded.append((spec.name, "BLOCKED"))
        elif spec.tier == "preview" and not flags.feature_preview_evaluators:
            excluded.append((spec.name, "PREVIEW_OFF"))
        elif restricted and spec.name in RESTRICTED_EVALUATORS:
            excluded.append((spec.name, "W65_IQ_TOOL_CONSTRAINT"))
        elif restricted and spec.name == "retrieval" and not iq_retrieval_canary_verified:
            excluded.append((spec.name, "IQ_RETRIEVAL_CANARY_REQUIRED"))
        elif not all(row.get(field) for field in spec.requires):
            excluded.append((spec.name, "MISSING_INPUTS"))
        else:
            selected.append(
                SelectedEvaluator(
                    spec.name,
                    spec.tier,
                    spec.tier == "ga" or (spec.tier == "preview" and flags.preview_evaluators_blocking),
                )
            )
    return EvaluationSelection(
        selected=tuple(selected),
        excluded=tuple(excluded),
        substitutions=("IQToolPathCheck", "CitationFaithfulness") if restricted else (),
        tool_classes=tuple(sorted(classes, key=lambda value: value.value)),
    )
