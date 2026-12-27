"""Authentication and honest availability for FinAgent's IQ endpoints."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from accelerator_common.iq import IQUnavailable
from app.infra.settings import Settings
from app.routers.iq import router
from auth_test_utils import bearer_headers, configure_test_auth


@pytest.fixture
def client(monkeypatch):
    configure_test_auth(monkeypatch)
    for name in (
        "IQ_FOUNDRY_ENABLED", "IQ_WEB_ENABLED", "IQ_WEB_BOUNDARY_SIGNOFF",
        "ALLOW_EXTERNAL_DATA_BOUNDARY", "ACCEL_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)
    app = FastAPI()
    app.state.settings = Settings(_env_file=None)
    app.include_router(router)
    return TestClient(app)


def test_status_requires_real_delegated_identity_and_does_not_claim_readiness(client):
    assert client.get("/api/iq/status").status_code == 401
    assert client.get("/api/iq/status", headers=bearer_headers("person", app_only=True)).status_code == 401
    response = client.get("/api/iq/status", headers=bearer_headers("person"))
    assert response.status_code == 200
    assert all(not status["live_verified"] for status in response.json().values())
    assert response.json()["foundry_iq"]["state"] == "disabled"
    assert response.json()["fabric_iq"]["state"] == "disabled"
    evaluation = client.get("/api/iq/evaluation/status", headers=bearer_headers("person"))
    assert evaluation.status_code == 200
    assert evaluation.json()["model_quality"] == "not_evaluated"


def test_research_rejects_arbitrary_free_text_and_missing_evidence_configuration(client):
    headers = bearer_headers("person")
    payload = {"provider": "foundry_iq", "ticker": "MSFT", "topic": "risk_factors"}
    assert client.post("/api/iq/research", json={**payload, "query": "free text"}, headers=headers).status_code == 422
    assert client.post("/api/iq/research", json=payload, headers=headers).status_code == 503
    assert client.post("/api/iq/research", json=payload).status_code == 401


@pytest.mark.parametrize(
    ("provider", "topic", "expected_filters"),
    [
        ("foundry_iq", "risk_factors", {"ticker": "MSFT"}),
        ("web_iq", "recent_news", {}),
    ],
)
def test_public_research_binds_sec_ticker_to_the_search_filter(
    client, monkeypatch, provider, topic, expected_filters
):
    observed = []

    async def execute(**kwargs):
        observed.append(kwargs["req"])
        raise IQUnavailable("test_provider_unavailable")

    monkeypatch.setattr("app.routers.iq.execute_iq", execute)
    response = client.post(
        "/api/iq/research",
        json={"provider": provider, "ticker": "msft", "topic": topic},
        headers=bearer_headers("person"),
    )
    assert response.status_code == 503
    assert observed[0].filters == expected_filters


def test_work_preview_requires_explicit_scope_and_remains_unconfigured(client):
    headers = bearer_headers("person")
    response = client.get("/api/iq/status", headers=headers)
    assert response.json()["work_iq_retrieval"]["state"] == "disabled"
    body = {
        "provider": "work_iq", "work_mode": "retrieval_preview",
        "work_url": "https://tenant.sharepoint.com/sites/Research", "iq_question": "Summarize.",
    }
    assert client.post("/api/iq/research", json=body, headers=headers).status_code == 503
    assert client.post("/api/iq/research", json={**body, "work_url": None}, headers=headers).status_code == 422


def test_m365_status_requires_valid_exact_document_bindings(client, monkeypatch):
    for name in ("IQ_WORK_ENABLED", "IQ_M365_RETRIEVAL_ENABLED", "IQ_WORK_BOUNDARY_SIGNOFF",
                 "ALLOW_EXTERNAL_DATA_BOUNDARY"):
        monkeypatch.setenv(name, "true")
    settings = client.app.state.settings.model_copy(update={
        "iq_obo_client_id": "client",
        "iq_m365_retrieval_scope_url": "https://tenant.sharepoint.com/sites/Research/Documents/Folder",
        "iq_m365_retrieval_consent_ref": "approved",
    })
    for bindings in (None, "[]", "not-json"):
        client.app.state.settings = settings.model_copy(update={"iq_m365_retrieval_approved_documents": bindings})
        status = client.get("/api/iq/status", headers=bearer_headers("person")).json()["m365_copilot_retrieval"]
        assert status["state"] == "blocked"
        assert "data-owner-approved exact document IDs and names" in status["missing"]
    bindings = json.dumps([{"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"}])
    client.app.state.settings = settings.model_copy(update={"iq_m365_retrieval_approved_documents": bindings})
    status = client.get("/api/iq/status", headers=bearer_headers("person")).json()["m365_copilot_retrieval"]
    assert "data-owner-approved exact document IDs and names" not in status["missing"]
