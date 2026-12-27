"""Model roles, alias resolution and reasoning-model parameter rules (P01-T02).

* :class:`ModelRole` - the runtime roles plus ``unknown`` (the APIM gateway dimension has six
  values; the runtime enum used to *select* a deployment has five, see seam S-02).
* :class:`ModelAliasResolver` - maps a role to a deployment alias. Defaults are the Caldova GA
  deployments from ``docs/architecture/model-deployment-inventory.md``; every role is
  overridable with ``MODEL_<ROLE>``. Candidates only become selections after G4 (D5 inventory).
* :func:`is_reasoning_model` / :func:`build_model_params` - the no-temperature rule. Keyed on
  the model *family*; ``gpt-5*``, ``o<digit>*`` and ``model-router*`` are reasoning-class and an
  unknown family fails safe to reasoning-class. Mirrors the legacy ``model_params.py`` helper
  (which must stay stdlib-only and is intentionally *not* imported here).
* :func:`validate_foundry_iq_planner_model` - the Foundry IQ agentic-retrieval planner LLM must
  be a ``gpt-4o``, ``gpt-4.1`` or ``gpt-5``-series deployment (EC-11).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional


class ModelRole(str, Enum):
    PLANNER = "planner"
    SPECIALIST = "specialist"
    SYNTHESIZER = "synthesizer"
    FAST = "fast"
    ROUTER = "router"
    UNKNOWN = "unknown"

    @classmethod
    def coerce(cls, value: "str | ModelRole | None") -> "ModelRole":
        """Lower-case/trim and allow-list; anything else is ``UNKNOWN`` (never the raw string)."""
        if isinstance(value, ModelRole):
            return value
        key = (value or "").strip().lower()
        try:
            return cls(key)
        except ValueError:
            return cls.UNKNOWN


#: Roles that can select a deployment (the gateway dimension additionally allows ``unknown``).
RUNTIME_ROLES: tuple[ModelRole, ...] = (
    ModelRole.PLANNER,
    ModelRole.SPECIALIST,
    ModelRole.SYNTHESIZER,
    ModelRole.FAST,
    ModelRole.ROUTER,
)

#: Caldova GA defaults (dev account ``aif-accel-dev-eus2``).
DEFAULT_ALIASES: Mapping[ModelRole, str] = {
    ModelRole.PLANNER: "gpt-5.4",
    ModelRole.SPECIALIST: "gpt-5.4",
    ModelRole.SYNTHESIZER: "gpt-5.6-sol",
    ModelRole.FAST: "gpt-5.4-mini",
    ModelRole.ROUTER: "model-router",
}
DEFAULT_JUDGE_ALIAS = "gpt-5.4-mini"

REASONING_MAX_COMPLETION_FLOOR = 4096
REASONING_MAX_COMPLETION_MULTIPLIER = 4
_SAMPLING_PARAMS = frozenset(
    {"temperature", "top_p", "presence_penalty", "frequency_penalty", "logprobs", "top_logprobs", "logit_bias"}
)

_REASONING_RE = re.compile(r"^(gpt-?5|o\d|model-router)")
_CLASSIC_RE = re.compile(r"^(gpt-?3|gpt-?35|gpt-?4|chat35|chat4|chat41|text-davinci)")
_FOUNDRY_IQ_PLANNER_RE = re.compile(r"^(gpt-?4o|gpt-?4\.1|gpt-?5)")


def is_reasoning_model(model: Optional[str], family: Optional[str] = None) -> bool:
    """True when the deployment is reasoning-class (unknown families fail safe to True)."""
    key = (family or "").strip().lower() or (model or "").strip().lower()
    if not key:
        return True
    if _REASONING_RE.match(key):
        return True
    return not _CLASSIC_RE.match(key)


def reasoning_completion_budget(legacy_max_tokens: Optional[int]) -> Optional[int]:
    """Floor/multiplier so hidden reasoning tokens never starve the visible answer."""
    if legacy_max_tokens is None:
        return None
    legacy = int(legacy_max_tokens)
    if legacy < REASONING_MAX_COMPLETION_FLOOR:
        return max(REASONING_MAX_COMPLETION_FLOOR, legacy * REASONING_MAX_COMPLETION_MULTIPLIER)
    return legacy


def build_model_params(
    model: Optional[str],
    *,
    api: str = "chat",
    family: Optional[str] = None,
    **params: Any,
) -> dict[str, Any]:
    """Adapt call parameters to the model family.

    ``api="chat"`` -> Chat Completions (``max_completion_tokens``); ``api="responses"`` ->
    Responses API (``max_output_tokens``); ``api="maf"`` -> MAF ``default_options``
    (``max_tokens`` stays the portable name). Classic models pass through unchanged (``None``
    values dropped). Reasoning-class drops sampling parameters and applies the budget floor.
    """
    cleaned = {k: v for k, v in params.items() if v is not None}
    if not is_reasoning_model(model, family):
        return cleaned
    for key in _SAMPLING_PARAMS:
        cleaned.pop(key, None)
    legacy = cleaned.pop("max_tokens", None)
    explicit = cleaned.pop("max_completion_tokens", None)
    output = cleaned.pop("max_output_tokens", None)
    budget = reasoning_completion_budget(next((v for v in (explicit, output, legacy) if v is not None), None))
    if budget is not None:
        target = {"chat": "max_completion_tokens", "responses": "max_output_tokens"}.get(api, "max_tokens")
        cleaned[target] = budget
    return cleaned


@dataclass(frozen=True)
class PlannerValidation:
    ok: bool
    reason: str = ""


def validate_foundry_iq_planner_model(model: Optional[str], family: Optional[str] = None) -> PlannerValidation:
    """Foundry IQ planner LLM must be ``gpt-4o``, ``gpt-4.1`` or ``gpt-5`` series (EC-11)."""
    key = (family or "").strip().lower() or (model or "").strip().lower()
    if not key:
        return PlannerValidation(False, "no planner model configured")
    if _FOUNDRY_IQ_PLANNER_RE.match(key):
        return PlannerValidation(True)
    if key.startswith("model-router"):
        return PlannerValidation(False, "model-router is not a validated Foundry IQ planner family; set an explicit family")
    return PlannerValidation(False, f"'{key}' is not a gpt-4o / gpt-4.1 / gpt-5 series model (EC-11)")


class ModelAliasResolver:
    """Role -> deployment alias, with env overrides (``MODEL_PLANNER`` etc.)."""

    def __init__(self, env: Optional[Mapping[str, str]] = None, *, require_planner_validation: bool = False) -> None:
        self._env = os.environ if env is None else env
        self._require_planner_validation = require_planner_validation

    def resolve(self, role: "ModelRole | str") -> str:
        coerced = ModelRole.coerce(role)
        if coerced is ModelRole.UNKNOWN:
            raise ValueError("cannot resolve a deployment for the 'unknown' model role")
        override = (self._env.get(f"MODEL_{coerced.name}") or "").strip()
        return override or DEFAULT_ALIASES[coerced]

    def resolve_judge(self) -> str:
        """Evaluation judge deployment (judge traffic is not a model role)."""
        return (self._env.get("MODEL_JUDGE") or "").strip() or DEFAULT_JUDGE_ALIAS

    def all_aliases(self) -> dict[str, str]:
        return {role.value: self.resolve(role) for role in RUNTIME_ROLES}

    def is_reasoning(self, role: "ModelRole | str") -> bool:
        return is_reasoning_model(self.resolve(role), self._env.get(f"MODEL_{ModelRole.coerce(role).name}_FAMILY"))

    def params_for(self, role: "ModelRole | str", *, api: str = "chat", **params: Any) -> dict[str, Any]:
        coerced = ModelRole.coerce(role)
        return build_model_params(
            self.resolve(coerced), api=api, family=self._env.get(f"MODEL_{coerced.name}_FAMILY"), **params
        )

    def validate_planner(self) -> PlannerValidation:
        """Foundry IQ planner check on the planner alias (raises if ``require_planner_validation``)."""
        result = validate_foundry_iq_planner_model(
            self.resolve(ModelRole.PLANNER), self._env.get("MODEL_PLANNER_FAMILY")
        )
        if not result.ok and self._require_planner_validation:
            raise ValueError(result.reason)
        return result
