"""Local interactive delegation is opt-in and limited to loopback."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from accelerator_common.settings.feature_flags import load_feature_flags
from app.infra.settings import Settings
from app.services.local_iq_guard import local_public_client_allowed


def settings(**overrides):
    return Settings(_env_file=None, IQ_LOCAL_PUBLIC_CLIENT_ENABLED=True, **overrides)


def test_local_public_client_requires_local_profile_loopback_and_explicit_approval():
    flags = load_feature_flags({"ACCEL_PROFILE": "local"})
    assert local_public_client_allowed(
        settings(BACKEND_HOST="127.0.0.1", IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved"), flags
    )
    for candidate, profile in (
        (settings(BACKEND_HOST="0.0.0.0", IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved"), flags),
        (settings(BACKEND_HOST="127.0.0.1"), flags),
        (settings(BACKEND_HOST="127.0.0.1", IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved"), load_feature_flags({})),
    ):
        with pytest.raises(ValueError):
            local_public_client_allowed(candidate, profile)


def test_local_public_client_rejects_nonloopback_transport(monkeypatch):
    import app.main as module

    configured = settings(BACKEND_HOST="127.0.0.1", IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved")
    monkeypatch.setattr(module, "Settings", lambda: configured)
    monkeypatch.setattr(module, "load_iq_flags_environment", lambda: {"ACCEL_PROFILE": "local"})
    monkeypatch.setattr(module, "configure_accelerator_observability", lambda **kwargs: None)
    app = module.create_app()
    remote = TestClient(app, base_url="http://localhost", client=("203.0.113.1", 5000))
    local = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5000))
    assert remote.get("/api/iq/status").status_code == 403
    assert local.get("/api/iq/status").status_code == 401
