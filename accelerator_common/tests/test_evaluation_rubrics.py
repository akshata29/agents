"""Synthetic metadata tests, not a financial golden dataset or quality evaluation."""

from __future__ import annotations

import hashlib
import json

import pytest

from accelerator_common.evaluation.local_runner import run_metadata_diagnostics
from accelerator_common.evaluation.rubrics import citation_faithfulness, iq_tool_path_check


def observation():
    name = "foundry_iq.retrieve"
    return {
        "data_class": "synthetic",
        "tool_events": [{"name": name, "provider": "foundry_iq", "arguments": {"value": "test"}}],
        "expected_tools": [name],
        "expected_provider_classes": ["foundry_iq"],
        "allowed_outcomes": ["allowed", "denied_acl"],
        "audit_events": [{"outcome": "denied_acl"}],
        "tool_schemas": {
            name: {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            }
        },
    }


def test_tool_path_checks_audited_denials_and_rejects_bad_arguments():
    row = observation()
    args = {key: value for key, value in row.items() if key != "data_class"}
    assert iq_tool_path_check(**args)["outcome"] == "passed"
    args["tool_events"][0]["arguments"] = {"value": 2}
    assert iq_tool_path_check(**args)["reason"] == "invalid_tool_arguments"


def test_tool_path_fails_closed_for_missing_audit_and_external_schema_references():
    row = observation()
    args = {key: value for key, value in row.items() if key != "data_class"}
    args["audit_events"] = []
    assert iq_tool_path_check(**args)["outcome"] == "inconclusive"
    args["audit_events"] = [{"outcome": "allowed"}]
    args["tool_schemas"]["foundry_iq.retrieve"] = {"$ref": "https://example.invalid/schema"}
    assert iq_tool_path_check(**args)["outcome"] == "inconclusive"


def test_citation_hash_does_not_claim_semantic_faithfulness():
    text = "synthetic text"
    citations = [{"citation_id": "c", "snippet_sha256": hashlib.sha256(text.encode()).hexdigest()}]
    assert citation_faithfulness(["c"], citations, {"c": text}) == {
        "outcome": "inconclusive", "reason": "entailment_not_assessed",
    }
    assert citation_faithfulness(["c"], citations, {"c": "different"})["outcome"] == "failed"


def test_runner_rejects_content_rows_and_requires_every_sdk_result(monkeypatch, tmp_path):
    data = tmp_path / "synthetic.jsonl"
    row = observation()
    data.write_text(json.dumps({**row, "response": "not metadata"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        run_metadata_diagnostics(data)
    data.write_text(json.dumps(row) + "\n", encoding="utf-8")
    import azure.ai.evaluation

    calls = []

    def fake_evaluate(**kwargs):
        calls.append(kwargs)
        return {"rows": [{"outputs.IQToolPathCheck.outcome": "passed"}]}

    monkeypatch.setattr(azure.ai.evaluation, "evaluate", fake_evaluate)
    result = run_metadata_diagnostics(data)
    assert result["non_gating"] and not result["model_quality_evaluated"]
    assert calls[0]["azure_ai_project"] is None and calls[0]["output_path"] is None
    monkeypatch.setattr(azure.ai.evaluation, "evaluate", lambda **kwargs: {"rows": [{}]})
    with pytest.raises(RuntimeError, match="incomplete diagnostic"):
        run_metadata_diagnostics(data)
