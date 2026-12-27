"""Shared fixtures: hermetic environment + observability global-state reset."""

from __future__ import annotations

import logging

import pytest

_ENV_PREFIXES = (
    "IQ_", "FEATURE_", "ENABLE_", "OBS_", "ACCEL_", "ALLOW_", "MODEL_", "AUTH_", "OTEL_", "AZURE_", "COSMOS",
    "APPLICATIONINSIGHTS", "FOUNDRY_", "REQUIRE_", "COMPLIANCE_", "M365_", "WORK_IQ", "PREVIEW_", "OBSERVABILITY_",
    "ENVIRONMENT", "APIM_",
)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch):
    import os

    for name in list(os.environ):
        if name.upper().startswith(_ENV_PREFIXES) or name.upper() in {"ENVIRONMENT"}:
            monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_observability():
    from accelerator_common.observability import otel

    otel.reset_for_tests()
    yield
    otel.reset_for_tests()


@pytest.fixture
def log_capture():
    """A handler that records formatted messages after any attached filters ran."""

    class _ListHandler(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.DEBUG)
            self.records: list[logging.LogRecord] = []
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)
            extras = {k: v for k, v in record.__dict__.items() if k not in logging.LogRecord("x", 0, "x", 0, "", (), None).__dict__ and k not in {"message", "asctime"}}
            self.lines.append(self.format(record) + " " + repr(extras))

    return _ListHandler()
