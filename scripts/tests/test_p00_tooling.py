"""Unit tests for the P00 tooling scripts (run in .venv-maf128 / CI; stdlib only)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]


def _load(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / relpath)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


check_prerelease = _load("check_prerelease", "check_prerelease.py")
smoke = _load("legacy_blackbox_smoke", "smoke/legacy_blackbox_smoke.py")
surface = _load("verify_maf_surface", "verify_maf_surface.py")


def test_prerelease_detection() -> None:
    for v in ("1.0.0b13", "1.0.0rc1", "0.66b3", "2.0.0a1", "1.0.0.dev3", "1.0.0b251120"):
        assert check_prerelease.is_prerelease(v), v
    for v in ("1.27.0", "3.14.5", "2.0.0", "26.1.0", "2025.1.1", "1.0.0.post1"):
        assert not check_prerelease.is_prerelease(v), v


def test_builtin_allowances_are_narrow() -> None:
    assert check_prerelease.builtin_allowance("opentelemetry-instrumentation-fastapi", "0.66b3")
    assert check_prerelease.builtin_allowance("azure-monitor-opentelemetry-exporter", "1.0.0b61")
    assert check_prerelease.builtin_allowance("agent-framework-purview", "1.0.0b261112") is None
    assert check_prerelease.builtin_allowance("azure-core-tracing-opentelemetry", "1.0.0b13") is None  # needs --allow
    assert check_prerelease.builtin_allowance("opentelemetry-sdk", "1.45.0rc1") is None


def test_prerelease_cli_rejects_bad_allow() -> None:
    assert check_prerelease.main(["--allow", "no-version-given"]) == 2


def test_surface_resolve_records_missing_instead_of_raising() -> None:
    assert surface.resolve("json:dumps")["status"] == "present"
    assert surface.resolve("json:nope_not_here")["status"] == "missing"
    assert surface.resolve("definitely_not_installed_pkg_xyz:Thing")["status"] == "not_installed"


def test_smoke_route_parser_handles_router_prefix(tmp_path: Path) -> None:
    src = tmp_path / "r.py"
    src.write_text(
        'from fastapi import APIRouter\nrouter = APIRouter(prefix="/api")\n'
        '@router.post("/input_task")\nasync def input_task(): ...\n'
        '@router.websocket("/ws/{sid}")\nasync def ws(): ...\n',
        encoding="utf-8",
    )
    routes = smoke.parse_routes(src)
    assert {(r["method"], r["path"]) for r in routes} == {("POST", "/api/input_task"), ("WEBSOCKET", "/api/ws/{sid}")}


def test_smoke_records_chato1_as_unrunnable_baseline() -> None:
    record = smoke.finagent_chato1_record()
    assert record["status"] == "unrunnable_retired_model"
    assert record["decision_ref"] == "PC-001"
    assert record["frozen_output"] is None


def test_smoke_has_no_offline_mode_and_exits_2_without_live_servers(capsys) -> None:
    src = (SCRIPTS / "smoke" / "legacy_blackbox_smoke.py").read_text(encoding="utf-8")
    assert "--offline-contract" not in src and "def offline_contract" not in src
    assert not hasattr(smoke, "offline_contract")
    # Nothing listens on this port: the CLI must refuse to produce a baseline (exit 2), never a fake pass.
    argv = ["--apps", "patterns", "--patterns-url", "http://127.0.0.1:9", "--out", str(SCRIPTS / "_never_written.json")]
    assert smoke.main(argv) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "not_run_live_endpoint_required" and out["unreachable_apps"] == ["patterns"]
    assert not (SCRIPTS / "_never_written.json").exists()


def test_smoke_scenario_passed_requires_real_check_results() -> None:
    assert smoke.scenario_passed({"checks": {"a": True, "b": True}})
    assert not smoke.scenario_passed({"checks": {"a": True, "b": False}})
    assert not smoke.scenario_passed({"scenario": "x"})  # no evidence -> not a pass
    assert smoke.scenario_passed({"passed": True})


def test_smoke_canary_scan_flags_leaks_and_forbidden_keys() -> None:
    clean = smoke.scan_payload_for_canaries({"redacted_text": "[REDACTED]"})
    assert clean["canaries_found"] == [] and clean["forbidden_keys_found"] == []
    leaky = smoke.scan_payload_for_canaries({"original_text": f"ssn {smoke.PII_CANARIES['ssn']}"})
    assert "ssn" in leaky["canaries_found"] and "original_text" in leaky["forbidden_keys_found"]
    assert all(c.startswith("000-") or "example.invalid" in c or c.startswith(("ACCT-", "555-", "Jane"))
               for c in smoke.PII_CANARIES.values())


def test_smoke_static_metadata_is_source_derived_only() -> None:
    meta = smoke.static_app_metadata("patterns")
    assert "mode" not in meta and meta["route_count"] >= 1
    json.dumps(meta)
