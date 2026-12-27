"""Canonical feature flags (seam S-01): one definition, accepted aliases, stricter-wins.

Rules (plan "Canonical environment variables and feature flags"):

* The canonical name wins; an alias is accepted with a ``DeprecationWarning`` + log line.
* When the canonical name and an alias (or two aliases) disagree, the **stricter** value wins
  and a warning is logged. For enabling flags the stricter value is ``false``; for guard flags
  (``FOUNDRY_IQ_REQUIRE_USER_ACL``, ``REQUIRE_*_APPROVAL``) it is ``true``.
* Preview packages are imported lazily and only when their flag is effectively true
  (:func:`import_preview`); nothing in this module imports a preview package.
* Dev conveniences (``ALLOW_DEV_SAMPLE_USER``, ``M365_ALLOW_DEV_AUTO_APPROVE``) are honoured
  only in the ``local`` observability environment, whatever the raw value says.
"""

from __future__ import annotations

import importlib
import logging
import os
import warnings
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

PROFILES = ("local", "demo", "dev", "test", "staging", "production")
_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f"}


class PreviewDisabledError(RuntimeError):
    """A preview-only capability was requested while its feature flag is false."""


@dataclass(frozen=True)
class FlagSpec:
    """Definition of one boolean flag."""

    name: str
    default: bool
    aliases: tuple[str, ...] = ()


def _spec(name: str, default: bool = False, aliases: tuple[str, ...] = ()) -> FlagSpec:
    return FlagSpec(name=name, default=default, aliases=aliases)


#: Canonical boolean flag table. ``ALLOW_EXTERNAL_DATA_BOUNDARY`` and the
#: ``REQUIRE_RECOMMENDATION_APPROVAL`` default are profile/compliance dependent and are
#: resolved in :func:`load_feature_flags`.
FLAG_SPECS: tuple[FlagSpec, ...] = (
    _spec("IQ_FOUNDRY_ENABLED", aliases=("FEATURE_FOUNDRY_IQ",)),
    _spec("IQ_WEB_ENABLED", aliases=("FEATURE_WEB_IQ",)),
    _spec("IQ_WORK_ENABLED", aliases=("FEATURE_WORK_IQ",)),
    _spec("IQ_M365_RETRIEVAL_ENABLED"),
    _spec("IQ_FABRIC_ENABLED", aliases=("FEATURE_FABRIC_IQ",)),
    _spec("IQ_WORK_BOUNDARY_SIGNOFF"),
    _spec("IQ_FABRIC_BOUNDARY_SIGNOFF"),
    _spec("IQ_WEB_BOUNDARY_SIGNOFF"),
    _spec("ALLOW_EXTERNAL_DATA_BOUNDARY"),  # default overridden by profile
    _spec("FOUNDRY_IQ_REQUIRE_USER_ACL", default=True),
    _spec("FEATURE_FOUNDRY_IQ_KB_MCP"),
    _spec("FEATURE_MAF_SEARCH_CONTEXT_PROVIDER"),
    _spec("FEATURE_WORK_IQ_PREVIEW"),
    _spec("FEATURE_FABRIC_IQ_PREVIEW"),
    _spec("WORK_IQ_ENABLE_ASK_TOOL"),
    _spec("FEATURE_HOSTED_AGENTS"),
    _spec("FEATURE_A2A", aliases=("FEATURE_A2A_ENABLED",)),
    _spec("FEATURE_FOUNDRY_GUARDRAILS"),
    _spec("FEATURE_PREVIEW_EVALUATORS"),
    _spec("FEATURE_AUTO_MODEL_ROUTER"),
    _spec("FEATURE_DECLARATIVE_WORKFLOWS"),
    _spec("FEATURE_PURVIEW_DLP"),
    _spec("FEATURE_AGENT_OPTIMIZER"),
    _spec("ENABLE_SENSITIVE_DATA", aliases=("OBSERVABILITY_ENABLE_SENSITIVE_DATA",)),
    _spec(
        "ENABLE_INSTRUMENTATION",
        default=True,
        aliases=("ENABLE_AGENT_TELEMETRY", "ENABLE_APPLICATION_INSIGHTS_EXPORT"),
    ),
    _spec("REQUIRE_PLAN_APPROVAL", default=True),
    _spec("REQUIRE_RESEARCH_PLAN_APPROVAL"),
    _spec("REQUIRE_RECOMMENDATION_APPROVAL"),  # default tracks COMPLIANCE_MODE_ENABLED
    _spec("COMPLIANCE_MODE_ENABLED"),
    _spec("M365_ALLOW_DEV_AUTO_APPROVE"),
    _spec("ALLOW_DEV_SAMPLE_USER"),
)
_SPEC_BY_NAME = {s.name: s for s in FLAG_SPECS}

#: Guard flags where ``true`` is the stricter value; for every other flag ``false`` is stricter.
_TRUE_IS_STRICT = frozenset(
    {
        "FOUNDRY_IQ_REQUIRE_USER_ACL",
        "REQUIRE_PLAN_APPROVAL",
        "REQUIRE_RESEARCH_PLAN_APPROVAL",
        "REQUIRE_RECOMMENDATION_APPROVAL",
    }
)


def parse_bool(raw: Optional[str]) -> Optional[bool]:
    """Parse an env string; unparsable / empty -> ``None`` (treated as unset)."""
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def strict_value(name: str) -> bool:
    """The more restrictive value of ``name`` (wins on canonical/alias conflict)."""
    return name in _TRUE_IS_STRICT


def resolve_flag(
    env: Mapping[str, str],
    name: str,
    *,
    default: bool,
    aliases: tuple[str, ...] = (),
) -> bool:
    """Resolve one flag with alias reconciliation and stricter-wins conflict handling."""
    seen: dict[str, bool] = {}
    for key in (name, *aliases):
        parsed = parse_bool(env.get(key))
        if parsed is None:
            continue
        seen[key] = parsed
        if key != name:
            warnings.warn(f"{key} is a deprecated alias of {name}", DeprecationWarning, stacklevel=3)
            logger.warning("flag.alias.deprecated alias=%s canonical=%s", key, name)
    if not seen:
        return default
    values = set(seen.values())
    if len(values) == 1:
        return next(iter(values))
    effective = strict_value(name)
    logger.warning("flag.conflict.stricter_wins flag=%s sources=%s effective=%s", name, sorted(seen), effective)
    return effective


def resolve_profile(env: Mapping[str, str]) -> str:
    raw = (env.get("ACCEL_PROFILE") or "").strip().lower()
    if not raw:
        return "production"
    if raw in PROFILES:
        return raw
    logger.warning("flag.profile.unknown value=%s effective=production", raw)
    return "production"


def resolve_obs_environment(env: Mapping[str, str]) -> str:
    raw = (env.get("OBS_ENVIRONMENT") or "").strip().lower()
    return raw or "production"


@dataclass(frozen=True)
class FeatureFlags:
    """Effective, immutable flag set. Build with :func:`load_feature_flags`."""

    profile: str
    obs_environment: str
    values: Mapping[str, bool] = field(default_factory=dict)
    iq_web_fallback: str = "none"
    preview_acceptance_id: Optional[str] = None
    run_kind: str = "production"

    def __getitem__(self, name: str) -> bool:
        return self.values[name]

    @property
    def is_local(self) -> bool:
        return self.obs_environment == "local"

    @property
    def iq_foundry_enabled(self) -> bool:
        return self.values["IQ_FOUNDRY_ENABLED"]

    @property
    def iq_web_enabled(self) -> bool:
        return self.values["IQ_WEB_ENABLED"]

    @property
    def iq_work_enabled(self) -> bool:
        return self.values["IQ_WORK_ENABLED"]

    @property
    def iq_fabric_enabled(self) -> bool:
        return self.values["IQ_FABRIC_ENABLED"]

    @property
    def allow_external_data_boundary(self) -> bool:
        return self.values["ALLOW_EXTERNAL_DATA_BOUNDARY"]

    @property
    def feature_hosted_agents(self) -> bool:
        return self.values["FEATURE_HOSTED_AGENTS"]

    @property
    def feature_a2a(self) -> bool:
        return self.values["FEATURE_A2A"]

    @property
    def feature_foundry_guardrails(self) -> bool:
        return self.values["FEATURE_FOUNDRY_GUARDRAILS"]

    @property
    def feature_preview_evaluators(self) -> bool:
        return self.values["FEATURE_PREVIEW_EVALUATORS"]

    @property
    def preview_evaluators_blocking(self) -> bool:
        """Preview evaluators are advisory unless an acceptance id is recorded."""
        return self.feature_preview_evaluators and bool(self.preview_acceptance_id)

    @property
    def enable_sensitive_data(self) -> bool:
        return self.values["ENABLE_SENSITIVE_DATA"]

    @property
    def foundry_iq_require_user_acl(self) -> bool:
        return self.values["FOUNDRY_IQ_REQUIRE_USER_ACL"]

    @property
    def allow_dev_sample_user(self) -> bool:
        return self.values["ALLOW_DEV_SAMPLE_USER"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "obs_environment": self.obs_environment,
            "iq_web_fallback": self.iq_web_fallback,
            "run_kind": self.run_kind,
            **dict(self.values),
        }


def load_feature_flags(env: Optional[Mapping[str, str]] = None) -> FeatureFlags:
    """Compute the effective flag set from ``env`` (default ``os.environ``)."""
    source: Mapping[str, str] = os.environ if env is None else env
    profile = resolve_profile(source)
    obs_env = resolve_obs_environment(source)
    is_local = obs_env == "local"

    values: dict[str, bool] = {}
    for spec in FLAG_SPECS:
        default = spec.default
        if spec.name == "ALLOW_EXTERNAL_DATA_BOUNDARY":
            default = profile in {"demo", "local"}
        values[spec.name] = resolve_flag(source, spec.name, default=default, aliases=spec.aliases)

    # REQUIRE_RECOMMENDATION_APPROVAL defaults to COMPLIANCE_MODE_ENABLED, and compliance
    # mode forces it on (stricter).
    if parse_bool(source.get("REQUIRE_RECOMMENDATION_APPROVAL")) is None:
        values["REQUIRE_RECOMMENDATION_APPROVAL"] = values["COMPLIANCE_MODE_ENABLED"]
    if values["COMPLIANCE_MODE_ENABLED"]:
        values["REQUIRE_RECOMMENDATION_APPROVAL"] = True

    # Delegated IQ sources need an explicit boundary sign-off (D2); without it they stay off.
    for iq, signoff in (
        ("IQ_WORK_ENABLED", "IQ_WORK_BOUNDARY_SIGNOFF"),
        ("IQ_FABRIC_ENABLED", "IQ_FABRIC_BOUNDARY_SIGNOFF"),
    ):
        if values[iq] and not values[signoff]:
            logger.warning("flag.iq.no_boundary_signoff flag=%s effective=false", iq)
            values[iq] = False
    # Preview sub-paths require their parent connector.
    for sub, parent in (
        ("FEATURE_WORK_IQ_PREVIEW", "IQ_WORK_ENABLED"),
        ("FEATURE_FABRIC_IQ_PREVIEW", "IQ_FABRIC_ENABLED"),
        ("FEATURE_FOUNDRY_IQ_KB_MCP", "IQ_FOUNDRY_ENABLED"),
        ("FEATURE_MAF_SEARCH_CONTEXT_PROVIDER", "IQ_FOUNDRY_ENABLED"),
        ("WORK_IQ_ENABLE_ASK_TOOL", "IQ_WORK_ENABLED"),
    ):
        if values[sub] and not values[parent]:
            values[sub] = False

    # Dev conveniences only ever apply locally.
    for dev_flag in ("ALLOW_DEV_SAMPLE_USER", "M365_ALLOW_DEV_AUTO_APPROVE"):
        if values[dev_flag] and not is_local:
            logger.warning("flag.dev_only.forced_off flag=%s obs_environment=%s", dev_flag, obs_env)
            values[dev_flag] = False

    fallback_raw = (source.get("IQ_WEB_FALLBACK") or source.get("FEATURE_TAVILY_FALLBACK") or "").strip().lower()
    if fallback_raw in {"tavily", "none"}:
        iq_web_fallback = fallback_raw
    elif fallback_raw in _TRUE:
        iq_web_fallback = "tavily"
    elif fallback_raw in _FALSE:
        iq_web_fallback = "none"
    else:
        iq_web_fallback = "tavily" if profile in {"demo", "local"} else "none"
    # Tavily sends free text outside the Azure boundary; without the boundary flag it is off.
    if iq_web_fallback == "tavily" and not values["ALLOW_EXTERNAL_DATA_BOUNDARY"]:
        iq_web_fallback = "none"

    run_kind = (source.get("ACCEL_RUN_KIND") or "production").strip().lower()
    if run_kind not in {"production", "evaluation", "redteam", "optimization"}:
        logger.warning("flag.run_kind.unknown value=%s effective=production", run_kind)
        run_kind = "production"

    return FeatureFlags(
        profile=profile,
        obs_environment=obs_env,
        values=values,
        iq_web_fallback=iq_web_fallback,
        preview_acceptance_id=(source.get("PREVIEW_ACCEPTANCE_ID") or None),
        run_kind=run_kind,
    )


def import_preview(flags: FeatureFlags, flag_name: str, module_name: str) -> ModuleType:
    """Lazily import a preview package, only if ``flag_name`` is effectively true.

    Raises :class:`PreviewDisabledError` *before* any import when the flag is false, so a
    default install never touches (or requires) a pre-release distribution.
    """
    if flag_name not in flags.values:
        raise KeyError(f"unknown feature flag: {flag_name}")
    if not flags.values[flag_name]:
        raise PreviewDisabledError(f"{module_name} is a preview package; set {flag_name}=true to enable it")
    return importlib.import_module(module_name)
