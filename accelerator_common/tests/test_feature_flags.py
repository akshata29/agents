"""P01-T02 / S-01: canonical flags, aliases, stricter-wins, lazy preview imports."""

from __future__ import annotations

import logging
import sys
import warnings

import pytest

from accelerator_common.settings import PreviewDisabledError, import_preview, load_feature_flags


def test_defaults_production() -> None:
    flags = load_feature_flags({})
    assert flags.profile == "production"
    assert not flags.iq_foundry_enabled and not flags.iq_web_enabled
    assert not flags.iq_work_enabled and not flags.iq_fabric_enabled
    assert flags.allow_external_data_boundary is False
    assert flags.foundry_iq_require_user_acl is True
    assert flags.enable_sensitive_data is False
    assert flags.feature_hosted_agents is False and flags.feature_a2a is False
    assert flags.feature_foundry_guardrails is False and flags.feature_preview_evaluators is False
    assert flags.iq_web_fallback == "none"
    assert flags.values["REQUIRE_PLAN_APPROVAL"] is True
    assert flags.values["REQUIRE_RESEARCH_PLAN_APPROVAL"] is False


def test_demo_profile_allows_external_boundary_and_tavily() -> None:
    flags = load_feature_flags({"ACCEL_PROFILE": "demo"})
    assert flags.allow_external_data_boundary is True
    assert flags.iq_web_fallback == "tavily"
    # explicit false still wins in demo
    flags = load_feature_flags({"ACCEL_PROFILE": "demo", "ALLOW_EXTERNAL_DATA_BOUNDARY": "false"})
    assert flags.allow_external_data_boundary is False
    assert flags.iq_web_fallback == "none"  # Tavily needs the boundary


def test_unknown_profile_falls_back_to_production() -> None:
    assert load_feature_flags({"ACCEL_PROFILE": "banana"}).profile == "production"


def test_alias_is_accepted_with_deprecation_warning() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        flags = load_feature_flags({"FEATURE_FOUNDRY_IQ": "true"})
    assert flags.iq_foundry_enabled is True
    assert any(issubclass(w.category, DeprecationWarning) and "FEATURE_FOUNDRY_IQ" in str(w.message) for w in caught)


def test_canonical_and_alias_agreeing_is_fine() -> None:
    flags = load_feature_flags({"IQ_WEB_ENABLED": "true", "FEATURE_WEB_IQ": "true"})
    assert flags.iq_web_enabled is True


def test_conflict_stricter_wins_for_enabling_flag(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    flags = load_feature_flags({"IQ_FOUNDRY_ENABLED": "true", "FEATURE_FOUNDRY_IQ": "false"})
    assert flags.iq_foundry_enabled is False
    assert any("stricter_wins" in r.getMessage() for r in caplog.records)
    flags = load_feature_flags({"FEATURE_A2A": "false", "FEATURE_A2A_ENABLED": "true"})
    assert flags.feature_a2a is False


def test_sensitive_data_alias_conflict_stricter_wins() -> None:
    flags = load_feature_flags({"ENABLE_SENSITIVE_DATA": "true", "OBSERVABILITY_ENABLE_SENSITIVE_DATA": "false"})
    assert flags.enable_sensitive_data is False


def test_guard_flag_true_is_stricter() -> None:
    # FOUNDRY_IQ_REQUIRE_USER_ACL has no alias but resolve_flag semantics: true is stricter
    from accelerator_common.settings.feature_flags import resolve_flag

    assert resolve_flag({"X": "false", "Y": "true"}, "FOUNDRY_IQ_REQUIRE_USER_ACL", default=True, aliases=()) is True
    assert (
        resolve_flag({"REQUIRE_PLAN_APPROVAL": "false", "ALIAS": "true"}, "REQUIRE_PLAN_APPROVAL", default=True, aliases=("ALIAS",))
        is True
    )


def test_work_and_fabric_need_boundary_signoff() -> None:
    flags = load_feature_flags({"IQ_WORK_ENABLED": "true", "IQ_FABRIC_ENABLED": "true"})
    assert not flags.iq_work_enabled and not flags.iq_fabric_enabled
    flags = load_feature_flags(
        {"IQ_WORK_ENABLED": "true", "IQ_WORK_BOUNDARY_SIGNOFF": "true", "FEATURE_WORK_IQ_PREVIEW": "true"}
    )
    assert flags.iq_work_enabled and flags.values["FEATURE_WORK_IQ_PREVIEW"]


def test_preview_subpath_needs_parent() -> None:
    flags = load_feature_flags({"FEATURE_WORK_IQ_PREVIEW": "true", "WORK_IQ_ENABLE_ASK_TOOL": "true"})
    assert not flags.values["FEATURE_WORK_IQ_PREVIEW"] and not flags.values["WORK_IQ_ENABLE_ASK_TOOL"]


def test_dev_conveniences_only_in_local() -> None:
    flags = load_feature_flags({"ALLOW_DEV_SAMPLE_USER": "true", "M365_ALLOW_DEV_AUTO_APPROVE": "true"})
    assert not flags.allow_dev_sample_user and not flags.values["M365_ALLOW_DEV_AUTO_APPROVE"]
    flags = load_feature_flags(
        {"ALLOW_DEV_SAMPLE_USER": "true", "M365_ALLOW_DEV_AUTO_APPROVE": "true", "OBS_ENVIRONMENT": "local"}
    )
    assert flags.allow_dev_sample_user and flags.values["M365_ALLOW_DEV_AUTO_APPROVE"]


def test_compliance_mode_forces_recommendation_approval() -> None:
    assert load_feature_flags({}).values["REQUIRE_RECOMMENDATION_APPROVAL"] is False
    assert load_feature_flags({"COMPLIANCE_MODE_ENABLED": "true"}).values["REQUIRE_RECOMMENDATION_APPROVAL"] is True
    assert load_feature_flags(
        {"COMPLIANCE_MODE_ENABLED": "true", "REQUIRE_RECOMMENDATION_APPROVAL": "false"}
    ).values["REQUIRE_RECOMMENDATION_APPROVAL"] is True


def test_preview_evaluators_advisory_without_acceptance_id() -> None:
    flags = load_feature_flags({"FEATURE_PREVIEW_EVALUATORS": "true"})
    assert flags.feature_preview_evaluators and not flags.preview_evaluators_blocking
    flags = load_feature_flags({"FEATURE_PREVIEW_EVALUATORS": "true", "PREVIEW_ACCEPTANCE_ID": "ACC-1"})
    assert flags.preview_evaluators_blocking


def test_run_kind_enum() -> None:
    assert load_feature_flags({"ACCEL_RUN_KIND": "evaluation"}).run_kind == "evaluation"
    assert load_feature_flags({"ACCEL_RUN_KIND": "weird"}).run_kind == "production"


def test_preview_import_is_lazy_and_gated() -> None:
    flags = load_feature_flags({})
    with pytest.raises(PreviewDisabledError):
        import_preview(flags, "FEATURE_A2A", "agent_framework_a2a_does_not_exist")
    assert "agent_framework_a2a_does_not_exist" not in sys.modules
    enabled = load_feature_flags({"FEATURE_A2A": "true"})
    with pytest.raises(ModuleNotFoundError):  # flag on -> real import attempted (package absent here)
        import_preview(enabled, "FEATURE_A2A", "agent_framework_a2a_does_not_exist")
    with pytest.raises(KeyError):
        import_preview(flags, "NOT_A_FLAG", "x")


def test_base_package_import_loads_no_preview_modules() -> None:
    import subprocess

    code = (
        "import sys, accelerator_common.settings, accelerator_common.identity, accelerator_common.foundry, "
        "accelerator_common.persistence, accelerator_common.observability;"
        "bad=[m for m in sys.modules if m.split('.')[0] in {'microsoft_agents','agent_framework_a2a','agent_framework_purview',"
        "'agent_framework_foundry_hosting','agent_framework_declarative','a2a'}];"
        "print(bad); raise SystemExit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
