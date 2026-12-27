"""Reasoning-model parameter compatibility helper (P01-T01 / DL-10, Deadline Lane).

IDENTICAL COPY POLICY
---------------------
This file is byte-for-byte identical in three legacy apps and is guarded by a SHA-256
parity test (``accelerator_common/tests/test_model_params_parity.py`` and each app's own
``test_model_params.py``). Do not edit one copy without editing all three and refreshing
``scripts/legacy_model_params.sha256``. It is standard-library only on purpose: the legacy
builds (``.venv-legacy``) must not import ``accelerator_common`` until P02.

WHY
---
Reasoning-class deployments (``gpt-5*``, ``o<digit>*``, ``model-router*``) reject
``temperature`` / ``top_p`` / penalty parameters and require ``max_completion_tokens``
instead of ``max_tokens`` on Chat Completions. The completion budget also covers hidden
reasoning tokens, so a small legacy ``max_tokens`` (for example 100 or 2000) can be consumed
entirely by reasoning and return an empty answer with ``finish_reason == "length"``. This
helper therefore applies a floor/multiplier to the budget for reasoning-class models.

CLASSIFICATION (fail-safe)
--------------------------
The decision is keyed on the *configured model family* (the deployment name, or an explicit
``family`` hint), never on a fixed list of legacy deployment names:

* ``gpt-5*``, ``o<digit>*``, ``model-router*`` -> reasoning-class.
* Explicitly known classic chat families (``gpt-3*``, ``gpt-4*`` and the legacy ``chat35`` /
  ``chat4`` / ``chat41`` aliases) -> classic, parameters pass through unchanged.
* **Anything else is treated as reasoning-class** (fail safe): omitting ``temperature`` is
  always accepted by the service, sending it to a reasoning model is a hard 400.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional

__all__ = [
    "REASONING_MAX_COMPLETION_FLOOR",
    "REASONING_MAX_COMPLETION_MULTIPLIER",
    "REASONING_UNSUPPORTED_PARAMS",
    "chat_params",
    "is_reasoning_model",
    "model_class",
    "reasoning_completion_budget",
    "sanitize_params",
]

#: Minimum completion budget for reasoning-class calls so hidden reasoning tokens cannot
#: starve the visible answer.
REASONING_MAX_COMPLETION_FLOOR = 4096
#: Multiplier applied to a small legacy ``max_tokens`` for reasoning-class calls.
REASONING_MAX_COMPLETION_MULTIPLIER = 4

#: Sampling / decoding parameters rejected by reasoning-class deployments.
REASONING_UNSUPPORTED_PARAMS = frozenset(
    {
        "temperature",
        "top_p",
        "presence_penalty",
        "frequency_penalty",
        "logprobs",
        "top_logprobs",
        "logit_bias",
    }
)

_REASONING_RE = re.compile(r"^(gpt-?5|o\d|model-router)")
_CLASSIC_RE = re.compile(r"^(gpt-?3|gpt-?35|gpt-?4|chat35|chat4|chat41|text-davinci)")


def _normalise(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def model_class(model: Optional[str], family: Optional[str] = None) -> str:
    """Return ``"reasoning"`` or ``"classic"`` for the configured model/family.

    ``family`` (when supplied and non-empty) wins over the deployment name, so a custom
    deployment name such as ``prod-planner`` can be pinned to a family explicitly.
    Unknown or empty values are ``"reasoning"`` (fail safe).
    """
    key = _normalise(family) or _normalise(model)
    if not key:
        return "reasoning"
    if _REASONING_RE.match(key):
        return "reasoning"
    if _CLASSIC_RE.match(key):
        return "classic"
    return "reasoning"


def is_reasoning_model(model: Optional[str], family: Optional[str] = None) -> bool:
    """True when the model must be called with reasoning-class parameters."""
    return model_class(model, family) == "reasoning"


def reasoning_completion_budget(legacy_max_tokens: Optional[int]) -> Optional[int]:
    """Map a legacy ``max_tokens`` to a reasoning-safe completion budget.

    ``None`` stays ``None`` (service default). A legacy value below the floor becomes
    ``max(4096, legacy * 4)``; a value already at or above the floor is kept unchanged.
    """
    if legacy_max_tokens is None:
        return None
    legacy = int(legacy_max_tokens)
    if legacy < REASONING_MAX_COMPLETION_FLOOR:
        return max(
            REASONING_MAX_COMPLETION_FLOOR,
            legacy * REASONING_MAX_COMPLETION_MULTIPLIER,
        )
    return legacy


def sanitize_params(
    model: Optional[str],
    params: Mapping[str, Any],
    *,
    api: str = "chat",
    family: Optional[str] = None,
) -> Dict[str, Any]:
    """Return call parameters adapted to the model family.

    ``api="chat"`` targets OpenAI Chat Completions (``max_tokens`` becomes
    ``max_completion_tokens`` for reasoning-class). ``api="maf"`` targets the legacy Agent
    Framework ``ChatOptions`` surface where ``max_tokens`` is the portable name (the client
    maps it to the service field), so only the floor/multiplier and sampling removal apply.
    Classic models are returned unchanged. Values that are ``None`` are dropped.
    """
    cleaned: Dict[str, Any] = {k: v for k, v in params.items() if v is not None}
    if not is_reasoning_model(model, family):
        return cleaned

    for key in REASONING_UNSUPPORTED_PARAMS:
        cleaned.pop(key, None)

    legacy_max = cleaned.pop("max_tokens", None)
    explicit_completion = cleaned.pop("max_completion_tokens", None)
    budget = reasoning_completion_budget(
        explicit_completion if explicit_completion is not None else legacy_max
    )
    if budget is not None:
        target = "max_tokens" if api == "maf" else "max_completion_tokens"
        cleaned[target] = budget
    return cleaned


def chat_params(
    model: Optional[str],
    *,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    max_tokens: Optional[int] = None,
    api: str = "chat",
    family: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Build keyword arguments for a chat call, adapted to the configured model family.

    Example::

        client.chat.completions.create(
            model=deployment,
            messages=messages,
            **chat_params(deployment, temperature=0.3, max_tokens=500),
        )
    """
    params: Dict[str, Any] = dict(extra)
    params["temperature"] = temperature
    params["top_p"] = top_p
    params["max_tokens"] = max_tokens
    return sanitize_params(model, params, api=api, family=family)
