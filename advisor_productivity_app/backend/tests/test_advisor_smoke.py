"""Bounded end-to-end smoke for the migrated Advisor backend (P02-T04 checkpoint).

Everything stubbed here is a labelled UNIT-TEST DOUBLE from ``conftest.py`` (model, Azure AI Language, Cosmos, token
credential). These tests prove how the application is *wired* and that its privacy / responsible-AI boundaries hold:

* data order: Speech -> managed PII redaction -> only redacted text reaches a model, a response, a log or a document;
* fail-closed: a PII failure or an unconfigured service is an explicit, content-free denial and calls no model;
* identity: shared JWT validation only (no EasyAuth principal header, no ``user_id`` in a body), owner-scoped access;
* recommendations: bound to the advisor-confirmed structured profile, abstain without it, never released.

They are NOT evidence about the managed services, model quality, deployed behaviour or acceptance of any phase.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from conftest import (
    CANARIES,
    NAME,
    RAW_TEXT,
    SSN,
    AsyncTokenCred,
    FakeCosmosClient,
    FakeLanguageClient,
    TokenCred,
    all_call_text,
    make_llm,
    make_pii,
    make_repository,
    make_settings,
    user_text,
)
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.agents.entity_pii_agent import EntityPIIAgent
from app.agents.planner_agent import SUPPORTED_WORKFLOWS, PlannerAgent, PlanValidationError, validate_plan
from app.agents.recommendation_agent import InvestmentRecommendationAgent
from app.agents.sentiment_agent import InvestmentSentimentAgent
from app.agents.speech_transcription_agent import (
    RecordingNoticeRequired,
    SpeechNotConfigured,
    SpeechTranscriptionAgent,
)
from app.agents.summarization_agent import InvestmentSummarizationAgent
from app.models.profile_models import ConfirmedClientProfile
from app.privacy.pii_service import PiiRedactionService
from app.privacy.redacted import RawTextRejected
from app.runtime import AdvisorRuntime, peek_runtime
from app.services.orchestration_service import OrchestrationService, peek_service

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"
SAMPLE_OID = "00000000-0000-0000-0000-000000000001"  # the shared development sample user (both dev flags required)
SPEECH_ENDPOINT = "https://spch-test.cognitiveservices.azure.com/"

COMPLETE_PROFILE = {
    "confirmed": True,
    "risk_tolerance": "moderate",
    "investment_objective": "balanced",
    "time_horizon": "3_to_10_years",
    "liquidity_needs": "moderate",
    "investment_experience": "limited",
}

#: What the (fake) model answers to the product-selection prompt: one traceable moderate-risk item, one traceable
#: high-risk item and one item that names no confirmed profile attribute (which must be dropped).
PRODUCT_REPLY = json.dumps(
    {
        "investment_recommendations": [
            {
                "type": "balanced_fund",
                "recommendation": "Discuss a diversified balanced category",
                "rationale": "Fits the confirmed objective and horizon.",
                "profile_attributes_used": ["investment_objective", "time_horizon"],
                "risk_level": "moderate",
                "priority": "high",
                "confidence": 0.7,
            },
            {
                "type": "sector_fund",
                "recommendation": "Discuss a concentrated sector category",
                "rationale": "Linked to the confirmed risk tolerance.",
                "profile_attributes_used": ["risk_tolerance"],
                "risk_level": "high",
                "priority": "medium",
            },
            {
                "type": "real_estate",
                "recommendation": "Discuss a property category",
                "rationale": "No stated link.",
                "profile_attributes_used": [],
                "risk_level": "high",
                "priority": "low",
            },
        ],
        "compliance_considerations": ["Disclosure review"],
        "summary": "Draft for the advisor.",
    }
)
#: Every other prompt gets this; it carries a model-supplied ``risk_tolerance`` that must never be adopted.
GENERIC_REPLY = json.dumps(
    {
        "overall_sentiment": "positive",
        "sentiment_score": 0.4,
        "risk_tolerance": "aggressive",
        "risk_tolerance_assessment": "aggressive",
        "investment_readiness": {"score": 0.9},
    }
)


def default_reply(messages, options):
    return PRODUCT_REPLY if "Advisor-confirmed client profile" in user_text(messages) else GENERIC_REPLY


def make_runtime(reply=default_reply, *, pii=None, repository=None, with_model=True, **settings):
    """A runtime over the labelled doubles: (runtime, fake chat client)."""
    llm, model = make_llm(reply) if with_model else (None, None)
    runtime = AdvisorRuntime(
        make_settings(**settings),
        pii=pii if pii is not None else make_pii(),
        llm=llm,
        repository=repository,
        speech_error="speech_endpoint_not_configured",
    )
    return runtime, model


def load_main():
    """Import ``app.main`` once under an explicit local-development environment (its settings are module-level)."""
    env = {"ENVIRONMENT": "development", "OBS_ENVIRONMENT": "local", "OBS_EXPORT_MODE": "none"}
    with mock.patch.dict(os.environ, env):
        import app.main as main
    return main


@contextlib.contextmanager
def served(monkeypatch, runtime, *, service=None):
    """Run the REAL lifespan (runtime install, service wiring, shutdown) with the runtime factory replaced by ours."""
    main = load_main()

    async def create(settings):
        return runtime

    monkeypatch.setattr(main, "init_observability", lambda fastapi_app: None)
    monkeypatch.setattr(main.AdvisorRuntime, "create", staticmethod(create))
    if service is not None:
        monkeypatch.setattr(main, "OrchestrationService", lambda rt: service)
    with TestClient(main.app) as http:
        yield http


def flat_routes(app):
    """Every concrete route. FastAPI >= 0.16x wraps ``include_router`` results in ``_IncludedRouter`` objects."""
    pending = list(app.routes)
    while pending:
        route = pending.pop(0)
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is not None:
            pending[0:0] = list(contexts())
            continue
        yield route


def is_websocket(route) -> bool:
    return "WebSocket" in type(getattr(route, "original_route", route)).__name__


def websocket_paths(app) -> list:
    """Full WebSocket paths (the effective route context of this FastAPI version leaves ``path`` empty)."""
    return sorted(
        getattr(route, "original_route", route).path for route in flat_routes(app) if is_websocket(route)
    )


def error_body(response):
    body = response.json()
    return body["detail"] if isinstance(body.get("detail"), dict) else body


def leaked(*blobs: str) -> list:
    return [canary for blob in blobs for canary in CANARIES if canary in blob]


# ==================================================================================== surface and lifespan
def test_openapi_exposes_the_expected_surface():
    main = load_main()
    paths = main.app.openapi()["paths"]
    operations = sum(1 for item in paths.values() for method in item if method in {"get", "post", "put", "patch", "delete"})
    assert operations >= 50
    for needed in (
        "/orchestration/sessions",
        "/orchestration/sessions/{session_id}/profile",
        "/recommendations/generate/{session_id}",
        "/history/sessions",
        "/health",
        "/api/config",
    ):
        assert needed in paths, needed
    sockets = websocket_paths(main.app)
    assert {"/transcription/ws/{session_id}", "/sentiment/ws/{session_id}"} <= set(sockets) and len(sockets) == 5


def test_health_reports_not_ready_until_the_lifespan_has_built_a_runtime():
    response = TestClient(load_main().app).get("/health")
    assert response.status_code == 503 and response.json()["status"] == "starting"


def test_lifespan_installs_and_clears_the_runtime_and_public_endpoints_are_content_free(dev_env, monkeypatch):
    runtime, _ = make_runtime()
    with served(monkeypatch, runtime) as http:
        assert peek_runtime() is runtime and peek_service() is not None
        health = http.get("/health")
        assert health.status_code == 200 and health.json()["status"] in {"healthy", "degraded"}
        config = http.get("/api/config")
        assert config.status_code == 200
        features = config.json()["features"]
        assert features["pii_redaction_managed"] is True
        assert features["recommendation_approval_required"] is True
        assert features["speaker_diarization"] is False
        assert features["real_time_transcription"] is False  # no speech service is configured here
        assert "://" not in health.text and "://" not in config.text
    assert peek_runtime() is None and peek_service() is None


async def test_the_real_runtime_degrades_explicitly_when_nothing_is_configured(dev_env):
    runtime = await asyncio.wait_for(AdvisorRuntime.create(make_settings()), timeout=60)
    try:
        status = runtime.status()
        assert status["model"]["ready"] is False and status["speech"]["ready"] is False
        assert status["persistence"]["ready"] is False and runtime.pii.status.ready is False
        assert status["speech"]["auth"] == "microsoft_entra_token_credential"
        assert status["compliance"]["recommendation_approval_required"] is True
    finally:
        await runtime.close()


#: Runs in a FRESH interpreter so the process-global logging / OpenTelemetry configuration installed by the real
#: ``init_observability`` cannot leak into this test process. It prints one content-free summary line.
_BOOT_SCRIPT = """
import json, sys
from fastapi.testclient import TestClient
import app.main as main
from app.runtime import peek_runtime
from app.services.orchestration_service import peek_service

raw = sys.argv[1]
out = {}


def body(response):
    data = response.json()
    return data["detail"] if isinstance(data.get("detail"), dict) else data


with TestClient(main.app) as http:
    health = http.get("/health")
    out["health"] = [health.status_code, health.json().get("status")]
    config = http.get("/api/config").json()
    out["services"] = config["services"]
    out["pii_managed"] = config["features"]["pii_redaction_managed"]
    out["create"] = http.post("/orchestration/sessions", json={"session_id": "boot-1"}).status_code
    denied = http.post("/orchestration/sessions/boot-1/transcript", json={"text": raw, "is_final": True})
    out["denied"] = [denied.status_code, body(denied).get("error")]
    out["denied_text"] = denied.text
    draft = http.post("/orchestration/sessions/boot-1/recommendations").json()["recommendations"]
    out["draft"] = [draft["status"], draft["released_to_client"]]
    out["history"] = http.get("/history/sessions").status_code
    out["speech_ready"] = http.get("/orchestration/health").json()["readiness"]["speech"]["ready"]
out["cleared"] = peek_runtime() is None and peek_service() is None
print("BOOT_SUMMARY=" + json.dumps(out))
"""


def test_the_real_lifespan_boots_degraded_and_denies_explicitly_with_no_azure_configuration(dev_env):
    """Nothing is stubbed except the environment: the REAL lifespan, shared observability and runtime start offline."""
    env = dict(os.environ)  # the autouse fixture already stripped every application variable; dev_env added three
    env.update(
        PYTHONPATH=os.pathsep.join([str(BACKEND_DIR), *[entry for entry in sys.path if entry]]),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-c", _BOOT_SCRIPT, RAW_TEXT],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-1500:]
    line = next((entry for entry in proc.stdout.splitlines() if entry.startswith("BOOT_SUMMARY=")), None)
    assert line is not None, proc.stdout[-1500:]
    out = json.loads(line.removeprefix("BOOT_SUMMARY="))
    assert out["health"] == [200, "degraded"]
    assert out["services"] == {"model": False, "pii_redaction": False, "speech": False, "history": False}
    assert out["pii_managed"] is False
    assert out["create"] == 200
    assert out["denied"] == [503, "pii_redaction_unavailable"]  # explicit denial, never a regex fallback in this mode
    assert out["draft"] == ["abstained", False]
    assert out["history"] == 503  # no repository configured: explicit, never an empty success
    assert out["speech_ready"] is False
    assert out["cleared"] is True
    assert not leaked(out["denied_text"], proc.stdout, proc.stderr)


# ============================================================================================ identity
def test_every_non_public_http_route_refuses_unauthenticated_callers(monkeypatch):
    public = {"/", "/api/status", "/health", "/api/config", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    runtime, model = make_runtime()
    open_routes, checked = [], 0
    with served(monkeypatch, runtime) as http:
        for route in flat_routes(http.app):
            if is_websocket(route) or route.path in public or not getattr(route, "methods", None):
                continue
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                body = {"json": {}} if method in {"POST", "PUT", "PATCH"} else {}
                status = http.request(method, path, **body).status_code
                checked += 1
                if status != 401:
                    open_routes.append((method, route.path, status))
        # every WebSocket route closes an unauthenticated connection (policy violation) before any capture or analysis
        for socket_path in websocket_paths(http.app):
            url = re.sub(r"\{[^}]+\}", "x", socket_path) + "?recording_notice_acknowledged=true"
            with pytest.raises(WebSocketDisconnect) as closed:
                with http.websocket_connect(url):
                    pass
            if closed.value.code != 1008:
                open_routes.append(("WS", socket_path, closed.value.code))
    assert checked >= 40
    assert open_routes == []
    assert model.calls == []


def test_spoofed_easyauth_headers_and_body_user_ids_are_not_identity(monkeypatch):
    runtime, model = make_runtime()
    spoof = {
        "x-ms-client-principal": "e30=",
        "x-ms-client-principal-id": "attacker",
        "x-ms-client-principal-name": "attacker@example.test",
    }
    with served(monkeypatch, runtime) as http:
        assert http.get("/orchestration/sessions", headers=spoof).status_code == 401
        assert http.get("/history/sessions", headers=spoof, params={"user_id": "attacker"}).status_code == 401
        denied = http.post("/sentiment/analyze", json={"text": RAW_TEXT, "user_id": "attacker"})
        assert denied.status_code == 401 and not leaked(denied.text)
        with pytest.raises(WebSocketDisconnect) as closed:
            with http.websocket_connect("/transcription/ws/s-1?recording_notice_acknowledged=true"):
                pass
        assert closed.value.code == 1008
    assert model.calls == []


@pytest.mark.parametrize("environment, allow", [("development", ""), ("production", "true"), ("", "true")])
def test_the_dev_sample_user_needs_both_flags(monkeypatch, environment, allow):
    if environment:
        monkeypatch.setenv("ENVIRONMENT", environment)
    if allow:
        monkeypatch.setenv("ALLOW_DEV_SAMPLE_USER", allow)
    runtime, _ = make_runtime()
    with served(monkeypatch, runtime) as http:
        assert http.get("/orchestration/sessions").status_code == 401


async def test_another_owners_session_is_refused_over_http_and_websocket(dev_env, monkeypatch):
    runtime, model = make_runtime()
    service = OrchestrationService(runtime)
    await service.create_session("another-owner", "owned-elsewhere")
    with served(monkeypatch, runtime, service=service) as http:
        for method, path in (
            ("get", "/orchestration/sessions/owned-elsewhere"),
            ("post", "/orchestration/sessions/owned-elsewhere/recommendations"),
            ("get", "/transcription/session/owned-elsewhere/transcript"),
        ):
            assert getattr(http, method)(path).status_code == 403, path
        body = {"text": RAW_TEXT, "is_final": True}
        assert http.post("/orchestration/sessions/owned-elsewhere/transcript", json=body).status_code == 403
        with pytest.raises(WebSocketDisconnect) as closed:
            with http.websocket_connect("/transcription/ws/owned-elsewhere?recording_notice_acknowledged=true"):
                pass
        assert closed.value.code == 1008
        assert http.get("/orchestration/sessions").json()["count"] == 0
    assert model.calls == []


# ==================================================================================== live capture gates
async def test_live_capture_needs_the_recording_notice_and_managed_redaction(dev_env, monkeypatch):
    runtime, _ = make_runtime(pii=PiiRedactionService(None))
    with served(monkeypatch, runtime) as http:
        with pytest.raises(WebSocketDisconnect) as no_notice:
            with http.websocket_connect("/transcription/ws/live-1"):
                pass
        assert no_notice.value.code == 1008
        with http.websocket_connect("/transcription/ws/live-1?recording_notice_acknowledged=true") as ws:
            event = ws.receive_json()
            assert event["type"] == "error" and event.get("error") == "pii_redaction_unavailable"
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 1013


async def test_an_unconfigured_speech_service_is_an_explicit_denial_never_a_fake_transcript(dev_env, monkeypatch):
    runtime, _ = make_runtime()  # managed PII is ready; speech is not configured
    with served(monkeypatch, runtime) as http:
        with http.websocket_connect("/transcription/ws/live-2?recording_notice_acknowledged=true") as ws:
            event = ws.receive_json()
            assert event["type"] == "error" and event.get("error") == "speech_unavailable"


def test_the_speech_agent_is_keyless_gated_and_never_enables_service_side_logging():
    import azure.cognitiveservices.speech as sdk
    from azure.core.credentials import AzureKeyCredential

    agent = SpeechTranscriptionAgent(make_settings(speech_endpoint=SPEECH_ENDPOINT), TokenCred())
    assert agent.speech_config.get_property(sdk.PropertyId.SpeechServiceConnection_EnableAudioLogging) == "false"
    diarizing = SpeechTranscriptionAgent(
        make_settings(speech_endpoint=SPEECH_ENDPOINT, enable_speaker_diarization=True), TokenCred()
    )
    assert diarizing.speech_config.get_property(sdk.PropertyId.SpeechServiceConnection_EnableAudioLogging) == "false"
    with pytest.raises(RecordingNoticeRequired):
        agent.create_continuous_recognizer()  # the default is fail-closed
    for flag in (False, None, 0, "true", 1):
        with pytest.raises(RecordingNoticeRequired):
            agent.create_continuous_recognizer(recording_notice_acknowledged=flag)
    for settings, credential, reason in (
        (make_settings(), TokenCred(), "speech_endpoint_not_configured"),
        (make_settings(speech_endpoint=SPEECH_ENDPOINT), None, "auth_unavailable"),
        (make_settings(speech_endpoint=SPEECH_ENDPOINT), AsyncTokenCred(), "sync_token_credential_required"),
        (make_settings(speech_endpoint=SPEECH_ENDPOINT), AzureKeyCredential("k"), "keyless_credential_required"),
    ):
        with pytest.raises(SpeechNotConfigured) as info:
            SpeechTranscriptionAgent(settings, credential)
        assert info.value.reason == reason
    source = (APP_DIR / "agents" / "speech_transcription_agent.py").read_text(encoding="utf-8")
    assert "_save_transcription" not in source and "json.dump(" not in source


# ================================================================= data order: redaction before any model
async def test_end_to_end_redaction_precedes_every_model_call_and_persistence_is_owner_scoped(
    dev_env, monkeypatch, capsys, caplog
):
    repository, _store, container = await make_repository()
    runtime, model = make_runtime(repository=repository)
    with served(monkeypatch, runtime) as http:
        assert http.post("/orchestration/sessions", json={"session_id": "adv-1"}).status_code == 200

        # free text is refused; the structured profile is accepted and its provenance is stamped by the server
        assert http.put("/orchestration/sessions/adv-1/profile", json={"confirmed": True, "notes": NAME}).status_code == 422
        stored = http.put("/orchestration/sessions/adv-1/profile", json={**COMPLETE_PROFILE, "confirmed_by": "attacker"})
        assert stored.status_code == 200, stored.text
        assert stored.json()["selection_ready"] is True
        assert stored.json()["client_profile"]["confirmed_by"] == SAMPLE_OID

        sent = http.post(
            "/orchestration/sessions/adv-1/transcript", json={"text": RAW_TEXT, "speaker": "client", "is_final": True}
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["sentiment_updated"] is True and not sent.json().get("errors")
        seen_by_model = all_call_text(model)
        assert len(model.calls) >= 2 and not leaked(seen_by_model)
        assert "[NAME REDACTED]" in seen_by_model

        snapshot = http.get("/orchestration/sessions/adv-1")
        transcript = http.get("/transcription/session/adv-1/transcript")
        assert snapshot.status_code == 200 and transcript.status_code == 200
        assert not leaked(sent.text, snapshot.text, transcript.text) and "[NAME REDACTED]" in transcript.text

        # recommendations: a draft bound to the confirmed profile, never released
        recommendations = http.post("/orchestration/sessions/adv-1/recommendations")
        assert recommendations.status_code == 200, recommendations.text
        draft = recommendations.json()["recommendations"]
        assert draft["status"] == "draft" and draft["released_to_client"] is False
        assert draft["release_status"] == "draft_pending_approval" and draft["human_review_required"] is True
        assert {item["type"] for item in draft["investment_recommendations"]} == {"balanced_fund", "sector_fund"}
        assert draft["metadata"]["dropped_untraceable_items"] == 1
        assert draft["metadata"]["uses_sentiment_or_readiness"] is False
        prompts = [user_text(call["messages"]) for call in model.calls]
        product_prompt = next(p for p in prompts if "Advisor-confirmed client profile" in p)
        assert "3_to_10_years" in product_prompt and "retirement" not in product_prompt.lower()
        assert "[NAME REDACTED]" not in product_prompt  # product selection never sees the transcript

        ended = http.post("/orchestration/sessions/adv-1/end", json={"auto_summary": True})
        assert ended.status_code == 200, ended.text
        assert ended.json()["persisted"] is True
        listing = http.get("/history/sessions")
        record = http.get("/history/sessions/adv-1")
        assert listing.status_code == 200 and [item["session_id"] for item in listing.json()] == ["adv-1"]
        assert record.status_code == 200

    stored_docs = json.dumps(list(container.items.values()), default=str)
    assert list(container.items) == [("advisor_session:adv-1", "adv-1")]
    assert all(doc["user_id"] == SAMPLE_OID for doc in container.items.values())
    assert FakeCosmosClient.last.database_requests == ["accelerator_state"]
    assert not leaked(ended.text, listing.text, record.text, stored_docs)
    assert "[NAME REDACTED]" in stored_docs
    for blob in (snapshot.text, ended.text, record.text, stored_docs):
        assert "aggressive" not in blob  # a model-supplied risk tolerance is never adopted
    captured = capsys.readouterr()
    assert not leaked(captured.out, captured.err, caplog.text)


@pytest.mark.parametrize(
    "make_failing_pii",
    [
        lambda: make_pii(FakeLanguageClient(fail_with=RuntimeError(f"{NAME} {SSN}"))),
        lambda: PiiRedactionService(None),
    ],
    ids=["managed-service-error", "not-configured"],
)
async def test_a_pii_failure_is_a_quarantine_denial_and_no_model_is_called(
    dev_env, monkeypatch, capsys, caplog, make_failing_pii
):
    runtime, model = make_runtime(pii=make_failing_pii())
    with served(monkeypatch, runtime) as http:
        assert http.post("/orchestration/sessions", json={"session_id": "adv-2"}).status_code == 200
        denials = [
            http.post("/orchestration/sessions/adv-2/transcript", json={"text": RAW_TEXT, "is_final": True}),
            http.post("/sentiment/analyze", json={"text": RAW_TEXT, "session_id": "adv-2"}),
            http.post("/entity-pii/extract-entities", json={"text": RAW_TEXT}),
        ]
        for denied in denials:
            assert denied.status_code == 503, denied.text
            assert error_body(denied)["error"] == "pii_redaction_unavailable"
            assert error_body(denied)["quarantined"] is True
            assert not leaked(denied.text)
        assert not leaked(http.get("/orchestration/sessions/adv-2").text)
    assert model.calls == []
    captured = capsys.readouterr()
    assert not leaked(captured.out, captured.err, caplog.text)


async def test_recommendations_over_http_abstain_without_a_complete_confirmed_profile(dev_env, monkeypatch):
    runtime, model = make_runtime()
    with served(monkeypatch, runtime) as http:
        http.post("/orchestration/sessions", json={"session_id": "adv-3"})
        draft = http.post("/orchestration/sessions/adv-3/recommendations").json()["recommendations"]
        assert draft["status"] == "abstained" and draft["abstention_reason"] == "profile_missing"
        http.put("/orchestration/sessions/adv-3/profile", json={"confirmed": False, "risk_tolerance": "moderate"})
        draft = http.post("/orchestration/sessions/adv-3/recommendations").json()["recommendations"]
        assert draft["status"] == "abstained" and draft["abstention_reason"] == "profile_incomplete"
        assert "investment_objective" in draft["missing_facts"] and "confirmation" in draft["missing_facts"]
        assert draft["released_to_client"] is False and draft["investment_recommendations"] == []
    assert model.calls == []


# ============================================================================================== agents
async def test_llm_agents_reject_raw_text_before_any_model_call():
    llm, model = make_llm(lambda messages, options: "{}")
    settings = make_settings()
    profile = ConfirmedClientProfile(**COMPLETE_PROFILE)
    with pytest.raises(RawTextRejected):
        await InvestmentSentimentAgent(settings, llm).analyze_investment_sentiment(RAW_TEXT)
    with pytest.raises(RawTextRejected):
        await InvestmentSentimentAgent(settings, llm).detect_compliance_concerns(RAW_TEXT)
    with pytest.raises(RawTextRejected):
        await InvestmentSummarizationAgent(settings, llm).generate_session_summary([{"text": RAW_TEXT}])
    with pytest.raises(RawTextRejected):
        await InvestmentSummarizationAgent(settings, llm).extract_action_items([RAW_TEXT])
    with pytest.raises(RawTextRejected):
        await EntityPIIAgent(settings, llm, make_pii()).extract_entities(RAW_TEXT)
    with pytest.raises(RawTextRejected):
        await InvestmentRecommendationAgent(settings, llm).generate_recommendations(RAW_TEXT, "s-1", profile)
    assert model.calls == []


async def test_sentiment_is_coaching_context_only_and_never_assesses_risk_tolerance():
    reply = json.dumps({"overall_sentiment": "ecstatic", "sentiment_score": 9, "risk_tolerance": "aggressive"})
    llm, model = make_llm(lambda messages, options: reply)
    agent = InvestmentSentimentAgent(make_settings(), llm)
    redacted = await make_pii().redact_text(RAW_TEXT)
    result = await agent.analyze_investment_sentiment(redacted, session_id="s-1", speaker="client")
    prompt = all_call_text(model).lower()
    assert not leaked(all_call_text(model))
    assert "do not assess the client's risk tolerance, suitability, or eligibility" in prompt
    assert "risk_tolerance" not in result and "aggressive" not in json.dumps(result)
    assert result["sentiment_score"] == 1.0  # clamped; an out-of-vocabulary label is not trusted
    assert result["overall_sentiment"] == "unknown"  # an out-of-vocabulary label is reported as unknown, not adopted
    assert result["metadata"]["use"] == "advisor_coaching_context_only"
    assert result["metadata"]["not_for_suitability"] is True


async def test_summaries_use_redacted_segments_and_only_human_approved_recommendations():
    reply = json.dumps(
        {
            "summary": "S",
            "risk_tolerance_assessment": "aggressive",
            "client_commitments": [{"commitment": "send forms", "timeline": "Friday"}],
        }
    )
    llm, model = make_llm(lambda messages, options: reply)
    agent = InvestmentSummarizationAgent(make_settings(), llm)
    segments = await make_pii().redact_segments([{"text": RAW_TEXT, "speaker": "client"}])
    draft = {"release_status": "draft_pending_approval", "investment_recommendations": [{"recommendation": "DRAFT-ONLY-ITEM"}]}
    result = await agent.generate_session_summary(segments, recommendations=draft, session_id="s-1")
    assert "DRAFT-ONLY-ITEM" not in all_call_text(model) and not leaked(all_call_text(model))
    assert "aggressive" not in json.dumps(result) and "risk_tolerance_assessment" not in result
    assert result["client_commitments"] == [{"commitment": "send forms", "timeline": "Friday"}]  # empty fields omitted
    assert result["metadata"]["ai_generated"] is True and result["metadata"]["human_review_required"] is True
    assert result["metadata"]["not_a_suitability_assessment"] is True
    approved = {"release_status": "approved", "investment_recommendations": [{"recommendation": "APPROVED-ITEM"}]}
    await agent.generate_session_summary(segments, recommendations=approved, session_id="s-1")
    assert "APPROVED-ITEM" in all_call_text(model)


async def test_entity_agent_redacts_first_and_reports_pii_as_counts_only():
    reply = json.dumps(
        {
            "investment_amounts": [{"value": "$50,000"}, {"value": SSN}],
            "ticker_symbols": [{"symbol": "VTI"}],
            "people": [{"name": NAME}],
            "bogus": [1],
        }
    )
    llm, model = make_llm(lambda messages, options: reply)
    agent = EntityPIIAgent(make_settings(), llm, make_pii())
    result = await agent.extract_all(RAW_TEXT)
    assert not leaked(json.dumps(result), all_call_text(model))
    assert result["pii"]["pii_found"] is True and result["pii"]["pii_count"] == 4
    assert result["pii"]["pii_by_type"] == {"email_addresses": 1, "names": 1, "phone_numbers": 1, "ssn": 1}
    assert result["pii"]["risk_level"] == "high"  # regression: category keys are lower-case in the redaction result
    assert "people" not in result["entities"] and "bogus" not in result["entities"]
    assert SSN not in json.dumps(result["entities"].get("investment_amounts", []))
    redaction = await agent.redact_pii(RAW_TEXT)
    assert not leaked(json.dumps(redaction)) and not ({"original_text", "redaction_map"} & set(redaction))
    assert await EntityPIIAgent(make_settings(), None, make_pii()).extract_entities(await make_pii().redact_text("")) == {}


async def test_recommendations_abstain_without_a_confirmed_profile_and_call_no_model():
    llm, model = make_llm(default_reply)
    agent = InvestmentRecommendationAgent(make_settings(), llm)
    redacted = await make_pii().redact_text(RAW_TEXT)
    cases = (
        (None, "profile_missing"),
        (ConfirmedClientProfile(**{**COMPLETE_PROFILE, "confirmed": False}), "profile_unconfirmed"),
        (ConfirmedClientProfile(confirmed=True, risk_tolerance="moderate"), "profile_incomplete"),
    )
    for profile, reason in cases:
        result = await agent.generate_recommendations(redacted, "s-1", client_profile=profile)
        assert result["status"] == "abstained" and result["abstention_reason"] == reason
        assert result["investment_recommendations"] == [] and result["released_to_client"] is False
    assert model.calls == []
    without_model = InvestmentRecommendationAgent(make_settings(), None)
    assert (await without_model.generate_recommendations(None, "s-1"))["status"] == "abstained"


async def test_recommendations_are_profile_bound_drafts_and_conduct_flags_only_remove_items():
    llm, model = make_llm(default_reply)
    agent = InvestmentRecommendationAgent(make_settings(), llm)
    redacted = await make_pii().redact_text(RAW_TEXT)
    profile = ConfirmedClientProfile(**COMPLETE_PROFILE)
    assert not [p for p in inspect.signature(agent.generate_recommendations).parameters if "sentiment" in p or "readiness" in p]

    result = await agent.generate_recommendations(redacted, "s-1", client_profile=profile)
    assert [item["type"] for item in result["investment_recommendations"]] == ["balanced_fund", "sector_fund"]
    assert result["status"] == "draft" and result["released_to_client"] is False
    assert result["release_status"] == "draft_pending_approval" and result["selection_basis"] == "confirmed_client_profile"
    prompts = [user_text(call["messages"]) for call in model.calls]
    product = next(p for p in prompts if "Advisor-confirmed client profile" in p)
    guidance = next(p for p in prompts if "Advisor-confirmed client profile" not in p)
    assert "3_to_10_years" in product and "retirement" not in product.lower()
    assert "retirement income" in guidance and "3_to_10_years" not in guidance and "investment_experience" not in guidance

    flagged = await agent.generate_recommendations(
        redacted, "s-1", client_profile=profile, compliance_flags=[{"severity": "high", "description": NAME}]
    )
    assert [item["type"] for item in flagged["investment_recommendations"]] == ["balanced_fund"]
    assert flagged["metadata"]["compliance_filtered"] is True
    assert flagged["compliance_considerations"][0].startswith("Conduct concerns were flagged")
    assert NAME not in all_call_text(model)  # a flag's free text is never read

    relaxed = InvestmentRecommendationAgent(
        make_settings(require_recommendation_approval=False, compliance_mode_enabled=False), llm
    )
    review_only = await relaxed.generate_recommendations(redacted, "s-1", client_profile=profile)
    assert review_only["release_status"] == "advisor_review_only" and review_only["released_to_client"] is False


async def test_planner_enforces_the_data_order_and_fails_without_echoing_input():
    planner = PlannerAgent(make_settings())
    for workflow in SUPPORTED_WORKFLOWS:
        plan = planner.build_plan(workflow, {"session_id": "s-1"})
        assert [step["id"] for step in plan["steps"]][:2] == ["transcription", "pii_redaction"]
        validate_plan(plan)
    plan = planner.build_plan("standard_advisor_session", {"session_id": "s-1"})
    broken = copy.deepcopy(plan)
    sentiment = next(step for step in broken["steps"] if step["id"] == "sentiment")
    dependency_key = next(key for key, value in sentiment.items() if value == ["pii_redaction"])
    sentiment[dependency_key] = ["transcription"]
    with pytest.raises(PlanValidationError):
        validate_plan(broken)

    assert (await planner.run({"session_id": "s-1", "workflow_type": "quick_analysis"}))["status"] == "planned"
    missing = await planner.run({"session_id": "", "workflow_type": "quick_analysis"})
    odd = await planner.run({"session_id": "s-1", "workflow_type": f"{NAME}-{SSN}"})
    assert missing["status"] == "failed" and odd["status"] == "failed" and not leaked(json.dumps(odd))
    capabilities = planner.get_capabilities()
    assert capabilities["uses_model"] is False and capabilities["executes_steps"] is False


# ============================================================================================ hygiene
def _banned_literals() -> list:
    """Built from fragments so this file never contains the retired symbols it scans for."""
    return [
        "Chat" + "Agent", "Chat" + "Message", "Agent" + "Thread", "AgentRun" + "Response", "AzureAI" + "Client",
        "AzureAIAgent" + "Client", "AzureOpenAI" + "ChatClient", "setup_" + "observability",
        "WorkflowOutput" + "Event", "set_start_" + "executor", "." + "run_stream(", "@ai_" + "function",
        "HostedMCP" + "Tool", "APIMHeader" + "Injector", "azure.ai." + "agents", "azure.ai." + "inference",
        "ClientSecret" + "Credential", "AZURE_OPENAI_API_" + "KEY", "AZURE_OPENAI_" + "KEY", "AzureKey" + "Credential",
        "from_connection_" + "string", "Ocp-Apim-Subscription-" + "Key", "chat" + "o1", "chat" + "4o",
        "chat41" + "mini", "gpt-" + "4o", "2024-08-01-" + "preview",
    ]


def _scan(root: Path) -> list:
    hits = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        hits += [(path.name, literal) for literal in _banned_literals() if literal in text]
        if re.search(r"(?<![\w.])print\(", text):
            hits.append((path.name, "print("))
    return hits


def test_application_code_has_no_retired_symbols_key_auth_or_print_calls(tmp_path):
    assert _scan(APP_DIR) == []
    planted = tmp_path / "planted.py"
    planted.write_text("client = " + "Chat" + "Agent()\nprint('x')\n", encoding="utf-8")
    assert {literal for _, literal in _scan(tmp_path)} == {"Chat" + "Agent", "print("}  # the scanner really detects


def test_requirements_use_the_shared_library_and_no_retired_dependencies():
    lines = [
        line.strip().lower()
        for line in (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "../../accelerator_common" in lines
    names = {re.split(r"[<>=\[ ;]", line, maxsplit=1)[0] for line in lines}
    assert not [n for n in names if n.startswith("agent-framework")]
    assert not names & {"azure-ai-agents", "azure-ai-inference", "openai", "environs", "flake8", "isort", "black", "requests"}
