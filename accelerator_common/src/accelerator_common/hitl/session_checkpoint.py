"""Native AgentSession serialization for durable workflow executors."""

from __future__ import annotations

import math
import re
from typing import Any

from agent_framework import AgentSession

_JWT = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"(?![A-Za-z0-9_-])"
)
_BEARER = re.compile(r"\bbearer\s+\S{8,}", re.IGNORECASE)
_SECRET_KEYS = frozenset(
    {"authorization", "token", "auth_token", "bearer_token", "access_token", "refresh_token",
     "id_token", "assertion", "credential", "credentials", "secret", "client_secret", "password", "api_key"}
)


def _validate_state(value: Any) -> None:
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, str):
        if _JWT.search(value) or _BEARER.search(value):
            raise ValueError("Native session contains credential material")
        return
    if isinstance(value, list):
        for item in value:
            _validate_state(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Native session state is not safe to checkpoint")
            if key.lower().replace("-", "_") in _SECRET_KEYS and item not in (None, ""):
                raise ValueError("Native session contains credential material")
            _validate_state(key)
            _validate_state(item)
        return
    raise ValueError("Native session state is not safe to checkpoint")


def _validate_serialized(serialized: dict[str, Any]) -> None:
    _validate_state(serialized.get("service_session_id"))
    _validate_state(serialized.get("state"))


def save_native_session(session: AgentSession) -> dict[str, Any]:
    serialized = session.to_dict()
    _validate_serialized(serialized)
    return {"agent_session": serialized}


def restore_native_session(state: dict[str, Any], session: AgentSession) -> AgentSession:
    # Checkpoints written before session-state support contain no executor state.
    if not state:
        return session
    if set(state) != {"agent_session"} or not isinstance(state["agent_session"], dict):
        raise ValueError("Invalid native session checkpoint")
    serialized = state["agent_session"]
    if (
        set(serialized) != {"type", "session_id", "service_session_id", "state"}
        or serialized.get("type") != "session"
        or serialized.get("session_id") != session.session_id
    ):
        raise ValueError("Native session checkpoint binding does not match")
    _validate_serialized(serialized)
    return AgentSession.from_dict(serialized)
