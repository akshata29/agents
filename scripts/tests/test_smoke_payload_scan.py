"""H-03: legacy_blackbox_smoke scans the ENTIRE response payload for raw PII canaries."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SMOKE = Path(__file__).resolve().parents[1] / "smoke" / "legacy_blackbox_smoke.py"
_spec = importlib.util.spec_from_file_location("legacy_blackbox_smoke_under_test", _SMOKE)
smoke = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = smoke
_spec.loader.exec_module(smoke)


def _ssn() -> str:
    return smoke.PII_CANARIES["ssn"]


def test_clean_payload_passes() -> None:
    scan = smoke.scan_payload_for_canaries({"redacted_text": "SSN ***-**-****", "redactions_made": 1})
    assert scan["canaries_found"] == []
    assert scan["forbidden_keys_found"] == []


def test_original_text_echo_is_detected_even_when_redacted_text_is_clean() -> None:
    payload = {"redacted_text": "SSN ***-**-****", "original_text": f"my ssn {_ssn()}"}
    scan = smoke.scan_payload_for_canaries(payload)
    assert "ssn" in scan["canaries_found"]
    assert "original_text" in scan["forbidden_keys_found"]


def test_canary_nested_in_redaction_map_is_detected() -> None:
    payload = {"redacted_text": "x", "nested": {"redaction_map": {_ssn(): "***"}}}
    scan = smoke.scan_payload_for_canaries(payload)
    assert "ssn" in scan["canaries_found"]
    assert "redaction_map" in scan["forbidden_keys_found"]


def test_none_payload_is_safe() -> None:
    assert smoke.scan_payload_for_canaries(None)["canaries_found"] == []


def test_offline_contract_declares_full_response_checks() -> None:
    scenarios = smoke.build_scenarios("advisor_productivity_app")
    redaction = next(s for s in scenarios if s["scenario"] == "pii_redaction_synthetic_canaries")
    assert "canary_absence_in_full_response" in redaction["checks"]
    assert "no_forbidden_response_keys" in redaction["checks"]
