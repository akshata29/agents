"""Test path bootstrap for the finagent backend tests.

Puts ``finagent_dynamic_app`` (for ``m365.host``) and ``finagent_dynamic_app/backend``
(for ``app``) on ``sys.path`` and clears host-local M365 environment so every test starts
fail-closed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_APP_ROOT = _BACKEND.parent

for _p in (str(_APP_ROOT), str(_BACKEND)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@pytest.fixture(autouse=True)
def _clean_m365_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("M365_HOST_ENV", "M365_ALLOW_DEV_AUTO_APPROVE", "OBS_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
