"""Run metadata-only synthetic diagnostics with the local Foundry evaluation SDK."""

from __future__ import annotations

import json
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from .rubrics import iq_tool_path_check

_FIELDS = frozenset({
    "data_class", "tool_events", "expected_tools", "expected_provider_classes",
    "allowed_outcomes", "audit_events", "tool_schemas",
})


def _validate_metadata_file(path: Path) -> int:
    if not path.is_file() or path.suffix.lower() != ".jsonl" or path.stat().st_size > 5_000_000:
        raise ValueError("A bounded synthetic metadata JSONL file is required")
    count = 0
    with path.open(encoding="utf-8") as source:
        for line in source:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or set(row) != _FIELDS or row.get("data_class") != "synthetic":
                raise ValueError("Only explicitly synthetic metadata rows are allowed")
            for name in ("tool_events", "expected_tools", "expected_provider_classes", "allowed_outcomes", "audit_events"):
                if not isinstance(row[name], list):
                    raise ValueError("Invalid metadata row")
            if not isinstance(row["tool_schemas"], dict):
                raise ValueError("Invalid metadata row")
            count += 1
    if not count:
        raise ValueError("At least one metadata row is required")
    return count


def run_metadata_diagnostics(path: str | Path) -> dict[str, Any]:
    """Run a local SDK diagnostic, not an accepted dataset or model-quality gate."""
    data = Path(path)
    count = _validate_metadata_file(data)
    try:
        installed = version("azure-ai-evaluation")
    except PackageNotFoundError as exc:
        raise RuntimeError("The optional azure-ai-evaluation SDK is not installed") from exc
    if installed != "1.18.12":
        raise RuntimeError("The local metadata runner requires verified azure-ai-evaluation 1.18.12")
    from azure.ai.evaluation import evaluate

    try:
        result = evaluate(
            data=str(data.resolve()),
            evaluators={"IQToolPathCheck": iq_tool_path_check},
            azure_ai_project=None,
            output_path=None,
            # 1.18.12's code client has no run_summary; inspect every returned row below.
            fail_on_evaluator_errors=False,
            _use_run_submitter_client=False,
            _use_pf_client=False,
        )
    except Exception as exc:
        raise RuntimeError("The local evaluation SDK failed") from exc
    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) != count:
        raise RuntimeError("The evaluation SDK returned incomplete results")
    outcomes = []
    for row in rows:
        outcome = row.get("outputs.IQToolPathCheck.outcome")
        if outcome not in {"passed", "failed", "inconclusive"}:
            raise RuntimeError("The evaluation SDK returned an incomplete diagnostic")
        outcomes.append(outcome)
    return {
        "kind": "synthetic_metadata_diagnostic",
        "non_gating": True,
        "sdk_version": installed,
        "rows": count,
        "passed": outcomes.count("passed"),
        "failed": outcomes.count("failed"),
        "inconclusive": outcomes.count("inconclusive"),
        "model_quality_evaluated": False,
    }
