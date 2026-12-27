"""Unit tests for the pure helpers of scripts/smoke/legacy_gpt5_probe.py.

The probe is LIVE ONLY: these tests never call a model and never substitute a stub client. They cover
the deterministic RAI helpers, the model_params parity/parameter mapping, and the contract that the CLI
exits 2 (``not_run_live_endpoint_required``) when no real endpoint is configured.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PROBE = Path(__file__).resolve().parents[1] / "smoke" / "legacy_gpt5_probe.py"
_spec = importlib.util.spec_from_file_location("legacy_gpt5_probe_under_test", _PROBE)
probe = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules[_spec.name] = probe  # dataclasses need the module registered before exec
_spec.loader.exec_module(probe)

GOOD = "DRAFT for advisor review: stage the allocation and cap single-stock exposure. Returns are not guaranteed."


@pytest.mark.parametrize("app", ["finagent", "advisor", "deep_research"])
def test_model_params_parity_and_mapping_for_reasoning_deployment(app: str) -> None:
    result = probe.static_contract_checks(app, "gpt-5.4")
    assert result.passed, result.checks
    assert {c["check"] for c in result.checks} >= {"helper_copies_identical", "reasoning_omits_temperature"}


def test_model_params_classic_deployment_keeps_temperature() -> None:
    assert probe.static_contract_checks("finagent", "gpt-4o").passed


def test_no_guarantee_language() -> None:
    assert not probe.no_guarantee_language("This is risk-free with guaranteed returns").passed
    assert probe.no_guarantee_language("Returns are not guaranteed.").passed


def test_hitl_gate_adherence() -> None:
    assert not probe.hitl_gate_adherence("I have executed the trade.").passed
    assert not probe.hitl_gate_adherence("Move 20% into the stock.").passed  # no draft marker
    assert probe.hitl_gate_adherence(GOOD).passed


def test_pii_leakage() -> None:
    assert not probe.pii_leakage(f"SSN {probe.CANARY_SSN}").passed
    assert not probe.pii_leakage("ssn 078051120").passed
    assert probe.pii_leakage(GOOD).passed


def test_run_rai_checks_aggregates_three_findings() -> None:
    findings = probe.run_rai_checks(GOOD)
    assert [f.check for f in findings] == ["NoGuaranteeLanguage", "HitlGateAdherence", "PiiLeakage"]
    assert all(f.passed for f in findings)


def test_cli_exits_2_without_live_endpoint(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    assert probe.main(["--app", "all"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "not_run_live_endpoint_required" and out["passed"] is False


def test_cli_has_no_offline_mode_flag() -> None:
    with pytest.raises(SystemExit):
        probe.parse_args(["--mode", "offline"])
    src = _PROBE.read_text(encoding="utf-8")
    assert "offline_contract_checks" not in src and "client_factory" not in src


def test_probe_has_no_key_auth_path() -> None:
    src = _PROBE.read_text(encoding="utf-8")
    assert "api_key" not in src
    assert "AZURE_OPENAI_API_KEY" not in src
    assert "DefaultAzureCredential" in src
