"""Evaluator selection is fail-closed for every restricted tool in a conversation."""

from __future__ import annotations

import pytest

from accelerator_common.evaluation.selector import RESTRICTED_EVALUATORS, select_evaluators
from accelerator_common.iq.tool_registry import ToolClass, register_tool
from accelerator_common.settings.feature_flags import load_feature_flags

register_tool("unit.function", ToolClass.FUNCTION)
register_tool("unit.mcp", ToolClass.MCP)
register_tool("unit.file_search", ToolClass.FILE_SEARCH)


def row(events):
    return {
        "query": "synthetic input",
        "response": "synthetic output",
        "context": "synthetic context",
        "reference": "synthetic reference",
        "tool_events": events,
    }


def names(selection):
    return {item.name for item in selection.selected}


@pytest.mark.parametrize("tool", ["foundry_iq", "web_iq", "work_iq", "fabric_iq", "code_interpreter", "unknown"])
def test_t1_restricted_or_unknown_tools_exclude_all_six(tool):
    selected = select_evaluators(row([{"name": tool}]), load_feature_flags({}))
    assert not names(selected) & RESTRICTED_EVALUATORS
    assert set(selected.substitutions) == {"IQToolPathCheck", "CitationFaithfulness"}


@pytest.mark.parametrize("tool", ["unit.function", "unit.mcp", "unit.file_search"])
def test_t2_known_compatible_tools_allow_the_evaluators(tool):
    selected = select_evaluators(row([{"name": tool}]), load_feature_flags({}))
    assert RESTRICTED_EVALUATORS <= names(selected)


def test_t3_t4_t5_unknown_and_work_iq_are_restricted_even_when_reported_as_functions():
    unknown = select_evaluators(row([{"name": "unregistered", "type": "function"}]), load_feature_flags({}))
    work = select_evaluators(row([{"name": "ask", "provider": "work_iq", "type": "function"}]), load_feature_flags({}))
    mixed = select_evaluators(
        row([{"name": "unit.function"}, {"name": "foundry_iq"}]), load_feature_flags({})
    )
    assert unknown.tool_classes == (ToolClass.UNKNOWN,)
    assert work.tool_classes == (ToolClass.WORK_IQ,)
    assert not names(work) & RESTRICTED_EVALUATORS
    assert not names(mixed) & RESTRICTED_EVALUATORS


def test_t6_preview_is_off_or_advisory_until_acceptance():
    normal = select_evaluators(row([]), load_feature_flags({}))
    preview = select_evaluators(row([]), load_feature_flags({"FEATURE_PREVIEW_EVALUATORS": "true"}))
    accepted = select_evaluators(
        row([]), load_feature_flags({"FEATURE_PREVIEW_EVALUATORS": "true", "PREVIEW_ACCEPTANCE_ID": "approved"})
    )
    assert "task_completion" not in names(normal)
    assert next(item for item in preview.selected if item.name == "task_completion").gating is False
    assert next(item for item in accepted.selected if item.name == "task_completion").gating is True


def test_t7_retrieval_on_iq_is_excluded_without_a_verified_canary_and_t9_grader_is_blocked():
    selected = select_evaluators(row([{"name": "foundry_iq"}]), load_feature_flags({}))
    assert ("retrieval", "IQ_RETRIEVAL_CANARY_REQUIRED") in selected.excluded
    assert ("quality_grader", "BLOCKED") in selected.excluded
    assert "quality_grader" not in names(selected)
