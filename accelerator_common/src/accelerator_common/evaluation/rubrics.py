"""Metadata-only deterministic checks; semantic faithfulness remains unassessed."""

from __future__ import annotations

import hashlib
from typing import Any

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from .selector import _tool_class


def _has_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return any(key in {"$ref", "$dynamicRef"} or _has_reference(item) for key, item in value.items())
    return isinstance(value, list) and any(_has_reference(item) for item in value)


def iq_tool_path_check(
    tool_events: list[dict],
    expected_tools: list[str],
    expected_provider_classes: list[str],
    allowed_outcomes: list[str],
    audit_events: list[dict],
    tool_schemas: dict[str, dict],
) -> dict[str, str]:
    """Compare observed tool/audit metadata with an explicitly supplied expectation."""
    if not expected_tools or not expected_provider_classes or not allowed_outcomes or not audit_events:
        return {"outcome": "inconclusive", "reason": "missing_expectations_or_audit"}
    if sorted(event.get("name", "") for event in tool_events) != sorted(expected_tools):
        return {"outcome": "failed", "reason": "unexpected_tool_path"}
    if sorted({_tool_class(event).value for event in tool_events}) != sorted(set(expected_provider_classes)):
        return {"outcome": "failed", "reason": "unexpected_provider_class"}
    if any(event.get("outcome") not in allowed_outcomes for event in audit_events):
        return {"outcome": "failed", "reason": "unexpected_audit_outcome"}
    for event in tool_events:
        name, arguments = event.get("name"), event.get("arguments")
        schema = tool_schemas.get(name) if isinstance(name, str) else None
        if not isinstance(arguments, dict) or not isinstance(schema, dict) or _has_reference(schema):
            return {"outcome": "inconclusive", "reason": "schema_not_locally_verifiable"}
        try:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema).validate(arguments)
        except SchemaError:
            return {"outcome": "inconclusive", "reason": "invalid_expected_schema"}
        except ValidationError:
            return {"outcome": "failed", "reason": "invalid_tool_arguments"}
    return {"outcome": "passed", "reason": "metadata_matches"}


def citation_faithfulness(
    cited_ids: list[str], citations: list[dict], synthetic_passages: dict[str, str]
) -> dict[str, str]:
    """Reject broken provenance, but never equate a matching hash with claim entailment."""
    if not cited_ids:
        return {"outcome": "inconclusive", "reason": "no_citations"}
    by_id = {citation.get("citation_id"): citation for citation in citations}
    for citation_id in cited_ids:
        citation = by_id.get(citation_id)
        passage = synthetic_passages.get(citation_id)
        if not citation or not isinstance(passage, str):
            return {"outcome": "failed", "reason": "citation_not_resolved"}
        if citation.get("snippet_sha256") != hashlib.sha256(passage.encode("utf-8")).hexdigest():
            return {"outcome": "failed", "reason": "citation_hash_mismatch"}
    return {"outcome": "inconclusive", "reason": "entailment_not_assessed"}
