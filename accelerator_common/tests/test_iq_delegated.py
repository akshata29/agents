"""Delegated IQ provider unit contracts; these are not live-tenant evidence."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import threading
import time
import traceback
from contextlib import asynccontextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from string import Template
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from accelerator_common.iq import (
    DataBoundary, IQCallContext, IQDenied, IQGateway, IQProvider, IQRequest, IQUnavailable, RunMode,
)
from accelerator_common.iq.delegation import DelegatedTokenBroker
from accelerator_common.iq.fabric_iq import FabricIQAdapter
from accelerator_common.iq.m365_copilot_retrieval import M365CopilotRetrievalAdapter
from accelerator_common.iq.native_cache import NativePublicClientCache
from accelerator_common.iq.work_iq import WorkIQAdapter
from accelerator_common.iq.work_iq_retrieval import WorkIQRetrievalAdapter
from accelerator_common.observability.redaction import RedactingLogFilter, RedactionPolicy
from accelerator_common.settings.feature_flags import load_feature_flags

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TENANT = "11111111-1111-1111-1111-111111111111"
_CLIENT = "22222222-2222-2222-2222-222222222222"
_USER = "33333333-3333-3333-3333-333333333333"
_PATH = "/me/drive/items/doc123/content"
_M365_DOCUMENTS = json.dumps([
    {"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"},
    {"drive_id": "b!test", "item_id": "doc2", "name": "excerpt.txt"},
])


def token(audience, scope, *, oid=_USER, app=False, expiry=300, client_id=_CLIENT):
    claims = {
        "iss": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
        "aud": audience, "tid": _TENANT, "oid": oid, "appid": client_id,
        "exp": int(time.time()) + expiry,
    }
    if scope:
        claims["scp"] = scope
    if app:
        claims["idtyp"] = "app"
    return jwt.encode(claims, _PRIVATE, algorithm="RS256")


def id_token(*, oid=_USER, tenant=_TENANT):
    return jwt.encode({
        "iss": f"https://login.microsoftonline.com/{tenant}/v2.0",
        "aud": _CLIENT, "tid": tenant, "oid": oid, "nonce": "unit-nonce", "exp": int(time.time()) + 300,
    }, _PRIVATE, algorithm="RS256")


def sdk_result(scope, *, oid=_USER, tenant=_TENANT, lifetime=300):
    return {
        "access_token": "opaque-unit-bearer",
        "token_type": "Bearer",
        "expires_in": lifetime,
        "scope": scope,
        "id_token": id_token(oid=oid, tenant=tenant),
        "id_token_claims": {"nonce": "unit-nonce"},
    }


def context(assertion=None):
    return IQCallContext(
        accelerator="finagent", session_id="s", run_id="r", run_mode=RunMode.INTERACTIVE,
        tenant_id=_TENANT, principal_oid=_USER, principal_hash="a" * 64,
        user_assertion=SecretStr(assertion or token(_CLIENT, "access_as_user")),
        allow_external_boundary=True, max_boundary=DataBoundary.M365_BOUNDARY,
    )


class Jwks:
    def get_signing_key_from_jwt(self, value):
        return SimpleNamespace(key=_PRIVATE.public_key())


def test_broker_cannot_be_configured_for_another_api_or_without_the_owned_scope():
    with pytest.raises(ValueError):
        DelegatedTokenBroker(tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=("other-api",), jwks=Jwks())
    with pytest.raises(ValueError):
        DelegatedTokenBroker(
            tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), inbound_required_scopes=(), jwks=Jwks()
        )


def install_obo(monkeypatch, state, calls, *, expected_assertion=None):
    import azure.identity
    import msal

    class Managed:
        def __init__(self, **kwargs):
            pass

        def get_token(self, scope):
            calls.append(("managed_scope", scope))
            return SimpleNamespace(token="opaque-managed-assertion")

        def close(self):
            calls.append(("managed_closed",))

    class Obo:
        def __init__(self, client_id, **kwargs):
            calls.append(("constructed", client_id, "timeout" in kwargs))
            self.assertion = kwargs["client_credential"]["client_assertion"]

        def acquire_token_on_behalf_of(self, *, user_assertion, scopes):
            calls.append(("obo", scopes))
            if expected_assertion is not None:
                calls.append(("caller_bound", user_assertion == expected_assertion))
            assert self.assertion() == "opaque-managed-assertion"
            return dict(state)

    monkeypatch.setattr(azure.identity, "ManagedIdentityCredential", Managed)
    monkeypatch.setattr(msal, "ConfidentialClientApplication", Obo)


def install_public(monkeypatch, state, calls):
    import msal

    class Interactive:
        def __init__(self, client_id, **kwargs):
            calls.append(("created", client_id, kwargs.get("timeout")))

        def acquire_token_interactive(self, *, scopes, **kwargs):
            calls.append(("scopes", tuple(scopes)))
            return dict(state)

    monkeypatch.setattr(msal, "PublicClientApplication", Interactive)


@pytest.mark.asyncio
async def test_obo_validates_inbound_and_accepts_sdk_opaque_token(monkeypatch):
    calls = []
    ctx = context()
    install_obo(
        monkeypatch, sdk_result("api://workiq.svc.cloud.microsoft/WorkIQ.Read"), calls,
        expected_assertion=ctx.user_assertion.get_secret_value(),
    )
    broker = DelegatedTokenBroker(tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks())
    access = await broker.get_token(ctx, "work")
    assert broker.token_for(access, ctx, "work") == "opaque-unit-bearer"
    assert "opaque-unit-bearer" not in repr(access)
    assert ("obo", ["api://workiq.svc.cloud.microsoft/WorkIQ.Read"]) in calls
    assert ("constructed", _CLIENT, False) in calls
    assert ("caller_bound", True) in calls
    assert ("managed_scope", "api://AzureADTokenExchange/.default") in calls
    assert calls[-1] == ("managed_closed",)
    calls.clear()
    with pytest.raises(IQDenied):
        await broker.get_token(context(token(_CLIENT, "", app=True)), "work")
    assert not calls
    with pytest.raises(IQDenied):
        await broker.get_token(context(token(_CLIENT, "access_as_user", oid="other")), "work")
    assert not calls
    with pytest.raises(IQDenied):
        await broker.get_token(context(token(_CLIENT, "access_as_user", expiry=10)), "work")
    assert not calls
    with pytest.raises(IQDenied, match="work_retrieval_approval_required"):
        await broker.get_token(context(), "work_retrieval")
    assert not calls
    with pytest.raises(IQDenied, match="m365_retrieval_consent_required"):
        await broker.get_token(context(), "m365_retrieval")
    assert not calls


@pytest.mark.asyncio
async def test_fabric_obo_uses_documented_resource_and_rejects_broader_scopes(monkeypatch):
    calls = []
    state = sdk_result("https://api.fabric.microsoft.com/DataAgent.Execute.All .default")
    install_obo(monkeypatch, state, calls)
    broker = DelegatedTokenBroker(tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks())
    assert await broker.get_token(context(), "fabric")
    assert ("obo", ["https://api.fabric.microsoft.com/.default"]) in calls
    state["scope"] = "DataAgent.Execute.All Item.ReadWrite.All"
    with pytest.raises(IQDenied, match="delegated_scope_not_approved"):
        await broker.get_token(context(), "fabric")
    state["scope"] = "https://analysis.windows.net/powerbi/api/DataAgent.Execute.All .default"
    with pytest.raises(IQDenied, match="delegated_scope_resource_mismatch"):
        await broker.get_token(context(), "fabric")


@pytest.mark.asyncio
async def test_broker_applies_inbound_caller_allowlist_without_confusing_client_with_api_audience(monkeypatch):
    calls = []
    install_obo(monkeypatch, sdk_result("WorkIQ.Read"), calls)
    caller_app = "44444444-4444-4444-4444-444444444444"
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,),
        inbound_allowed_app_ids=(caller_app,), jwks=Jwks(),
    )
    assert await broker.get_token(context(token(_CLIENT, "access_as_user", client_id=caller_app)), "work")
    calls.clear()
    with pytest.raises(IQDenied, match="invalid_delegated_token"):
        await broker.get_token(context(token(_CLIENT, "access_as_user", client_id=_CLIENT)), "work")
    assert not calls
    with pytest.raises(IQDenied, match="invalid_delegated_token"):
        await broker.get_token(context(token("other-api", "access_as_user", client_id=caller_app)), "work")
    assert not calls
    with pytest.raises(IQDenied, match="delegated_identity_or_scope_mismatch"):
        await broker.get_token(context(token(_CLIENT, "unrelated_scope", client_id=caller_app)), "work")
    assert not calls


@pytest.mark.asyncio
async def test_local_public_client_requests_read_scopes_and_rejects_a_different_user(monkeypatch):
    calls = []
    state = sdk_result("Files.Read.All Sites.Read.All email")
    install_public(monkeypatch, state, calls)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True, allow_m365_retrieval=True,
    )
    assert await broker.get_token(context(), "m365_retrieval")
    assert calls[0] == ("created", _CLIENT, 30)
    assert calls[1][1] == (
        "https://graph.microsoft.com/Files.Read.All", "https://graph.microsoft.com/Sites.Read.All",
    )
    state["id_token"] = id_token(oid="another-user")
    with pytest.raises(IQDenied, match="delegated_identity_or_scope_mismatch"):
        await broker.get_token(context(), "m365_retrieval")
    state["id_token"] = id_token(tenant="44444444-4444-4444-4444-444444444444")
    with pytest.raises(IQDenied, match="native_identity_invalid"):
        await broker.get_token(context(), "m365_retrieval")
    state["id_token"] = id_token()
    state["id_token_claims"] = {"nonce": "different"}
    with pytest.raises(IQDenied, match="delegated_identity_or_scope_mismatch"):
        await broker.get_token(context(), "m365_retrieval")
    state["id_token_claims"] = {"nonce": "unit-nonce"}
    for extra in ("Mail.Read", "User.Read", ".default"):
        state["scope"] = f"Files.Read.All Sites.Read.All {extra}"
        with pytest.raises(IQDenied, match="delegated_scope_not_approved"):
            await broker.get_token(context(), "m365_retrieval")
    state["scope"] = "https://other.invalid/Files.Read.All Sites.Read.All"
    with pytest.raises(IQDenied, match="delegated_scope_resource_mismatch"):
        await broker.get_token(context(), "m365_retrieval")


@pytest.mark.asyncio
async def test_local_fabric_uses_documented_mcp_resource_and_rejects_extra_permissions(monkeypatch):
    calls = []
    state = sdk_result("DataAgent.Execute.All .default")
    install_public(monkeypatch, state, calls)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True,
    )
    assert await broker.get_token(context(), "fabric")
    assert calls[1] == ("scopes", ("https://api.fabric.microsoft.com/.default",))
    state["scope"] = "DataAgent.Execute.All Item.ReadWrite.All"
    with pytest.raises(IQDenied, match="delegated_scope_not_approved"):
        await broker.get_token(context(), "fabric")


@pytest.mark.asyncio
async def test_sdk_expiry_and_missing_scope_metadata_fail_closed(monkeypatch):
    calls = []
    state = sdk_result("WorkIQ.Read", lifetime=10)
    install_public(monkeypatch, state, calls)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True,
    )
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        await broker.get_token(context(), "work")
    state["expires_in"] = 300
    state.pop("scope")
    with pytest.raises(IQDenied, match="delegated_scope_metadata_missing"):
        await broker.get_token(context(), "work")


@pytest.mark.asyncio
async def test_native_wait_cannot_outlive_the_owned_api_assertion(monkeypatch):
    import msal

    start = int(time.time())
    ctx = context(token(_CLIENT, "access_as_user", expiry=60))
    state = sdk_result("WorkIQ.Read", lifetime=3600)

    class Interactive:
        def __init__(self, client_id, **kwargs):
            pass

        def acquire_token_interactive(self, *, scopes, **kwargs):
            monkeypatch.setattr("accelerator_common.iq.delegation.time.time", lambda: start + 61)
            return state

    monkeypatch.setattr(msal, "PublicClientApplication", Interactive)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True,
    )
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        await broker.get_token(ctx, "work")


@pytest.mark.asyncio
async def test_native_validation_failure_does_not_expose_sdk_error_details(monkeypatch):
    class FailingJwks:
        calls = 0

        def get_signing_key_from_jwt(self, value):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(key=_PRIVATE.public_key())
            raise RuntimeError("unit-secret-canary")

    install_public(monkeypatch, sdk_result("WorkIQ.Read"), [])
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=FailingJwks(),
        local_public_client=True,
    )
    with pytest.raises(IQDenied, match="native_identity_invalid") as error:
        await broker.get_token(context(), "work")
    assert "unit-secret-canary" not in "".join(traceback.format_exception(error.value))


def install_real_msal_obo_http(monkeypatch, body):
    import azure.identity
    import msal
    import requests

    def response(url, text):
        result = requests.Response()
        result.status_code = 200
        result.url = url
        result._content = text.encode("utf-8")
        result.headers["Content-Type"] = "application/json"
        return result

    class Http:
        def get(self, url, **kwargs):
            assert url.startswith(f"https://login.microsoftonline.com/{_TENANT}/")
            return response(url, json.dumps({
                "authorization_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/authorize",
                "token_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token",
                "issuer": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
            }))

        def post(self, url, **kwargs):
            assert url == f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token"
            return response(url, body)

    class Managed:
        def __init__(self, **kwargs):
            pass

        def get_token(self, scope):
            return SimpleNamespace(token="opaque-unit-client-assertion")

        def close(self):
            pass

    real_application = msal.ConfidentialClientApplication

    def offline_application(client_id, **kwargs):
        return real_application(client_id, http_client=Http(), instance_discovery=False, **kwargs)

    monkeypatch.setattr(azure.identity, "ManagedIdentityCredential", Managed)
    monkeypatch.setattr(msal, "ConfidentialClientApplication", offline_application)


def install_real_msal_public_timeout(monkeypatch, calls, *, wait=None, closed=None):
    import msal
    import msal.oauth2cli.oauth2
    import requests

    def response(url):
        result = requests.Response()
        result.status_code = 200
        result.url = url
        result._content = json.dumps({
            "authorization_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/authorize",
            "token_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token",
            "issuer": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
        }).encode("utf-8")
        result.headers["Content-Type"] = "application/json"
        return result

    class Http:
        def get(self, url, **kwargs):
            return response(url)

        def post(self, url, **kwargs):
            pytest.fail("No token endpoint call is expected")

    real_application = msal.PublicClientApplication
    real_interactive = real_application.acquire_token_interactive

    def offline_application(client_id, **kwargs):
        return real_application(client_id, http_client=Http(), instance_discovery=False, **kwargs)

    def capture_interactive(self, *, scopes, **kwargs):
        calls.append(("interactive", kwargs["timeout"], kwargs["prompt"], tuple(scopes)))
        return real_interactive(self, scopes=scopes, **kwargs)

    class NoCallback:
        def __init__(self, *, port):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.append(("closed",))
            if closed is not None:
                closed.set()

        def get_port(self):
            return 9876

        def get_auth_response(self, *, timeout, **kwargs):
            calls.append(("callback_wait", timeout))
            if wait is not None:
                wait()
            return None

    monkeypatch.setattr(real_application, "acquire_token_interactive", capture_interactive)
    monkeypatch.setattr(msal, "PublicClientApplication", offline_application)
    monkeypatch.setattr(msal.oauth2cli.oauth2, "_AuthCodeReceiver", NoCallback)


@pytest.mark.asyncio
async def test_real_msal_public_callback_timeout_is_bounded_and_safely_classified(monkeypatch, caplog):
    calls = []
    install_real_msal_public_timeout(monkeypatch, calls)
    caplog.set_level(logging.WARNING)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True, allow_m365_retrieval=True,
    )
    with pytest.raises(IQUnavailable, match="delegated_exchange_unavailable") as error:
        await broker.get_token(context(), "m365_retrieval")
    assert calls == [
        ("interactive", 600, "select_account", (
            "https://graph.microsoft.com/Files.Read.All", "https://graph.microsoft.com/Sites.Read.All",
        )),
        ("callback_wait", 600),
        ("closed",),
    ]
    assert "phase=interactive category=sdk_browser_timeout detail=BrowserInteractionTimeoutError" in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "opaque-unit-token" not in caplog.text and "unit-authcode-canary" not in caplog.text
    assert "unit-authcode-canary" not in "".join(traceback.format_exception(error.value))


@pytest.mark.asyncio
async def test_cancelled_native_wait_still_closes_receiver_when_sdk_call_finishes(monkeypatch):
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()

    def wait():
        entered.set()
        release.wait(5)

    install_real_msal_public_timeout(monkeypatch, [], wait=wait, closed=closed)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True,
    )
    task = asyncio.create_task(broker.get_token(context(), "work"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(closed.wait, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "cancel_timeout", "cancel_late_success"])
@pytest.mark.parametrize("use_cache", [False, True])
async def test_real_msal_token_post_timeout_closes_receiver_and_never_resumes_graph(
    monkeypatch, caplog, outcome, use_cache,
):
    import msal.oauth2cli.oauth2
    import requests

    entered, release, closed, request_finished = (
        threading.Event(), threading.Event(), threading.Event(), threading.Event(),
    )
    receiver_exit = []
    callback_waits = []
    network_timeouts = []
    graph_calls = []
    token_url = f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token"

    class StalledTokenPost(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                entered.set()
                release.wait(5)
                if outcome == "cancel_late_success":
                    body = json.dumps({
                        "access_token": "opaque-unit-token",
                        "token_type": "Bearer",
                        "expires_in": 300,
                        "scope": "Files.Read.All Sites.Read.All",
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            finally:
                request_finished.set()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), StalledTokenPost)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original_request = requests.Session.request

    def offline_request(session, method, url, **kwargs):
        if url.endswith("/.well-known/openid-configuration"):
            network_timeouts.append(("discovery", kwargs.get("timeout")))
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response._content = json.dumps({
                "authorization_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/authorize",
                "token_endpoint": token_url,
                "issuer": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
            }).encode("utf-8")
            response.headers["Content-Type"] = "application/json"
            return response
        assert url == token_url
        network_timeouts.append(("token_post", kwargs.get("timeout")))
        try:
            return original_request(session, method, f"http://127.0.0.1:{server.server_port}/token", **kwargs)
        except requests.exceptions.ReadTimeout as exc:
            raise requests.exceptions.ReadTimeout("opaque-unit-token unit-authcode-canary") from exc

    class SyntheticReceiver:
        def __init__(self, *, port):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, tb):
            receiver_exit.append(exc_type)
            closed.set()

        def get_port(self):
            return 9876

        def get_auth_response(self, *, timeout, state, **kwargs):
            callback_waits.append(timeout)
            return {"code": "unit-authcode-canary", "state": state}

    class Evidence:
        def __init__(self):
            self.events = []
            self.citations = []

        async def write_audit(self, record):
            self.events.append(dict(record))

        async def write_citations(self, citations):
            self.citations.extend(citations)

    class Safety:
        async def redact(self, text):
            return text

        async def screen(self, query, passages):
            pass

    def graph_transport(**kwargs):
        graph_calls.append(True)
        raise AssertionError("Graph transport must not be constructed")

    monkeypatch.setattr("accelerator_common.iq.delegation._NATIVE_HTTP_TIMEOUT_SECONDS", 0.75)
    monkeypatch.setattr(requests.Session, "request", offline_request)
    monkeypatch.setattr(msal.oauth2cli.oauth2, "_AuthCodeReceiver", SyntheticReceiver)
    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", graph_transport)
    caplog.set_level(logging.WARNING)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True, allow_m365_retrieval=True,
        native_public_client_cache=NativePublicClientCache() if use_cache else None,
    )
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/SelectedFolder"
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    evidence = Evidence()
    flags = load_feature_flags({
        "ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "local", "IQ_WORK_ENABLED": "true",
        "IQ_WORK_BOUNDARY_SIGNOFF": "true", "IQ_M365_RETRIEVAL_ENABLED": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    })
    gateway = IQGateway(flags=flags, providers={IQProvider.WORK_IQ: adapter}, safety=Safety(), evidence=evidence)
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    task = asyncio.create_task(gateway.retrieve(IQProvider.WORK_IQ, req, context()))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert callback_waits == [600]
        assert network_timeouts == [("discovery", 0.75), ("token_post", 0.75)]
        if outcome.startswith("cancel"):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(evidence.events) == 1 and evidence.events[0]["denial_reason_code"] == "interrupted"
            if outcome == "cancel_late_success":
                release.set()
        else:
            with pytest.raises(IQUnavailable, match="delegated_exchange_unavailable") as error:
                await task
            assert evidence.events[-1]["denial_reason_code"] == "delegated_exchange_unavailable"
            assert "category=sdk_network_timeout detail=RequestsTimeout" in caplog.text
            assert "unit-authcode-canary" not in "".join(traceback.format_exception(error.value))
        assert await asyncio.to_thread(closed.wait, 3)
        assert receiver_exit == ([None] if outcome == "cancel_late_success" else [requests.exceptions.ReadTimeout])
        assert not graph_calls and not evidence.citations
        if outcome.startswith("cancel"):
            assert len(evidence.events) == 1 and evidence.events[0]["denial_reason_code"] == "interrupted"
        assert "opaque-unit-token" not in caplog.text and "unit-authcode-canary" not in caplog.text
    finally:
        release.set()
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        if entered.is_set():
            assert request_finished.wait(3)
        assert not thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "category", "detail"),
    [
        ("unsupported_argument", "sdk_type_error", "TypeError"),
        ("configuration", "sdk_value_error", "ValueError"),
        ("other_timeout", "sdk_timeout_error", "TimeoutError"),
        ("other_exception", "sdk_exception", "OtherException"),
        ("oauth", "oauth_error", "access_denied"),
        ("unknown_oauth", "oauth_error", "other"),
        ("malformed", "malformed_response", "none"),
    ],
)
async def test_native_failures_log_only_safe_classification_before_graph(monkeypatch, caplog, failure, category, detail):
    import msal

    canaries = ("opaque-unit-token", "unit-authcode-canary")
    transports = []

    class Interactive:
        def __init__(self, client_id, **kwargs):
            if failure == "configuration":
                raise ValueError(" ".join(canaries))

        if failure == "unsupported_argument":
            def acquire_token_interactive(self, *, scopes, prompt):
                pytest.fail("Unsupported timeout argument should fail before this method")
        else:
            def acquire_token_interactive(self, *, scopes, **kwargs):
                if failure == "other_timeout":
                    raise TimeoutError(" ".join(canaries))
                if failure == "other_exception":
                    raise RuntimeError(" ".join(canaries))
                if failure == "oauth":
                    return {"error": "access_denied", "error_description": " ".join(canaries)}
                if failure == "unknown_oauth":
                    return {"error": canaries[1], "access_token": canaries[0]}
                return {"token_type": "Bearer", "error_description": " ".join(canaries)}

    monkeypatch.setattr(msal, "PublicClientApplication", Interactive)
    monkeypatch.setattr(
        "accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient",
        lambda **kwargs: transports.append(True),
    )
    caplog.set_level(logging.WARNING)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True, allow_m365_retrieval=True,
    )
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/SelectedFolder"
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    with pytest.raises(IQUnavailable, match="delegated_exchange_unavailable") as error:
        await adapter.retrieve(req, context())
    phase = "client_initialization" if failure == "configuration" else (
        "interactive" if failure in {"unsupported_argument", "other_timeout", "other_exception"} else "response"
    )
    assert f"phase={phase} category={category} detail={detail}" in caplog.text
    assert "elapsed_ms=" in caplog.text and not transports
    text = caplog.text + "".join(traceback.format_exception(error.value)) + repr([r.__dict__ for r in caplog.records])
    assert all(canary not in text for canary in canaries)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    '{"access_token":"opaque-unit-secret',
    '{"refresh_token":"opaque-unit-secret", "nested":',
    '{"id_token":"opaque-unit-secret',
    '{"other":"opaque-unit-secret',
    "opaque-unit-secret",
])
@pytest.mark.parametrize("propagate", [True, False])
async def test_real_msal_malformed_response_is_sanitized_before_all_handlers(monkeypatch, body, propagate):
    leaf = logging.getLogger("msal.oauth2cli.oauth2")
    parent = logging.getLogger("msal.oauth2cli")
    root = logging.getLogger()
    captures = []

    class Capture(logging.StreamHandler):
        def __init__(self, stream):
            super().__init__(stream)
            self.snapshots = []

        def emit(self, record):
            self.snapshots.append({key: repr(value) for key, value in record.__dict__.items()})
            super().emit(record)

    for logger in (leaf, parent, root):
        stream = io.StringIO()
        handler = Capture(stream)
        if logger is root:
            handler.addFilter(RedactingLogFilter(RedactionPolicy(sensitive_data=True)))
        monkeypatch.setattr(logger, "handlers", [handler])
        monkeypatch.setattr(logger, "filters", [])
        monkeypatch.setattr(logger, "level", logging.DEBUG)
        if logger is not root:
            monkeypatch.setattr(logger, "propagate", propagate if logger is leaf else True)
        captures.append((stream, handler))

    install_real_msal_obo_http(monkeypatch, body)
    broker = DelegatedTokenBroker(tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks())
    with pytest.raises(IQUnavailable, match="delegated_exchange_unavailable"):
        await broker.get_token(context(), "work")
    leaf.error("unrelated SDK diagnostic: %s", "safe-code")
    for index, (stream, handler) in enumerate(captures):
        assert "opaque-unit-secret" not in stream.getvalue(), "synthetic token response reached a handler"
        assert "opaque-unit-secret" not in repr(handler.snapshots)
        if index == 0 or propagate:
            assert "msal.token_response_malformed" in stream.getvalue()
            assert "unrelated SDK diagnostic: safe-code" in stream.getvalue()


@pytest.mark.asyncio
async def test_real_msal_valid_opaque_response_still_succeeds_offline(monkeypatch):
    install_real_msal_obo_http(monkeypatch, json.dumps({
        "access_token": "opaque-unit-valid",
        "token_type": "Bearer",
        "expires_in": 300,
        "scope": "WorkIQ.Read",
    }))
    broker = DelegatedTokenBroker(tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks())
    ctx = context()
    access = await broker.get_token(ctx, "work")
    assert broker.token_for(access, ctx, "work") == "opaque-unit-valid"


@pytest.mark.parametrize("propagate", [True, False])
def test_real_msal_callback_logs_are_sanitized_at_source_before_handlers(monkeypatch, propagate):
    from accelerator_common.observability.logging import install_msal_token_response_filter
    from msal.oauth2cli.authcode import _AuthCodeHandler

    leaf = logging.getLogger("msal.oauth2cli.authcode")
    parent = logging.getLogger("msal.oauth2cli")
    root = logging.getLogger()
    captures = []

    class Capture(logging.StreamHandler):
        def __init__(self, stream):
            super().__init__(stream)
            self.snapshots = []

        def emit(self, record):
            self.snapshots.append({key: repr(value) for key, value in record.__dict__.items()})
            super().emit(record)

    for logger in (leaf, parent, root):
        stream = io.StringIO()
        handler = Capture(stream)
        if logger is root:
            handler.addFilter(RedactingLogFilter(RedactionPolicy(sensitive_data=True)))
        monkeypatch.setattr(logger, "handlers", [handler])
        monkeypatch.setattr(logger, "filters", [])
        monkeypatch.setattr(logger, "level", logging.DEBUG)
        if logger is not root:
            monkeypatch.setattr(logger, "propagate", propagate if logger is leaf else True)
        captures.append((stream, handler))

    install_msal_token_response_filter()
    handler = object.__new__(_AuthCodeHandler)
    handler.server = SimpleNamespace(
        auth_state="unit-state", success_template=Template("ok"), error_template=Template("failed"), auth_response={},
    )
    handler._send_full_response = lambda *args, **kwargs: None
    handler._process_auth_response({"code": "unit-authcode-canary", "state": "unit-state"})
    handler.log_message('"%s" %s %s', "/?code=unit-authcode-canary", 200, "ok")
    leaf.info("Open a browser on this device to visit: https://example.invalid/?state=unit-state-canary")
    leaf.warning("Found no browser in current environment. Auth URI: https://example.invalid/?state=unit-state-canary")
    try:
        raise ValueError("unit-authcode-canary")
    except ValueError:
        leaf.exception("_browse(...) unsuccessful")
    leaf.info("unrelated SDK diagnostic: %s", "safe-code")
    for index, (stream, capture) in enumerate(captures):
        text = stream.getvalue() + repr(capture.snapshots)
        assert "unit-authcode-canary" not in text and "unit-state-canary" not in text
        if index == 0 or propagate:
            assert "msal.callback_response_received" in text
            assert "msal.callback_http_request" in text
            assert "msal.browser_launch_requested" in text
            assert "msal.browser_unavailable" in text
            assert "unrelated SDK diagnostic: safe-code" in text


@pytest.mark.asyncio
async def test_only_the_issuing_broker_and_original_request_can_use_the_access(monkeypatch):
    calls = []
    install_public(monkeypatch, sdk_result("WorkIQ.Read"), calls)
    broker = DelegatedTokenBroker(
        tenant_id=_TENANT, client_id=_CLIENT, inbound_audiences=(_CLIENT,), jwks=Jwks(),
        local_public_client=True,
    )
    ctx = context()
    access = await broker.get_token(ctx, "work")
    with pytest.raises(IQDenied, match="delegated_token_not_issued"):
        broker.token_for(replace(access, _token=SecretStr("caller-supplied")), ctx, "work")
    with pytest.raises(IQDenied, match="delegated_token_not_issued"):
        broker.token_for("caller-supplied", ctx, "work")
    with pytest.raises(IQDenied, match="delegated_token_context_mismatch"):
        broker.token_for(access, ctx.model_copy(update={"run_id": "different"}), "work")
    with pytest.raises(IQDenied, match="delegated_token_context_mismatch"):
        broker.token_for(access, ctx, "fabric")
    monkeypatch.setattr("accelerator_common.iq.delegation.time.time", lambda: access.expires_on - 29)
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        broker.token_for(access, ctx, "work")


class Broker:
    def __init__(self):
        self.calls = []

    async def get_token(self, ctx, resource):
        self.calls.append(resource)
        return resource

    def token_for(self, access, ctx, resource):
        assert access == resource
        return "opaque-unit-bearer"


class WorkSession:
    def __init__(self, *, error=False):
        self.calls = []
        self.error = error

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in ("fetch", "fetch_blob", "delete_entity")])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            return SimpleNamespace(isError=True, structuredContent=None)
        if name == "fetch":
            return SimpleNamespace(isError=False, structuredContent={
                "results": [{"statusCode": 200, "data": {
                    "id": "doc123", "name": "note.txt", "webUrl": "https://tenant.sharepoint.com/note",
                }}],
            })
        body = b"synthetic document"
        return SimpleNamespace(isError=False, structuredContent={
            "statusCode": 200, "contentType": "text/plain", "sizeBytes": len(body),
            "base64Content": base64.b64encode(body).decode(),
        })


@pytest.mark.asyncio
async def test_work_iq_reads_only_explicitly_approved_document_and_never_calls_write_tools(monkeypatch):
    session, broker = WorkSession(), Broker()

    @asynccontextmanager
    async def transport(endpoint, token):
        yield session

    monkeypatch.setattr("accelerator_common.iq.work_iq.delegated_mcp", transport)
    adapter = WorkIQAdapter(token_broker=broker, approved_paths=(_PATH,))
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"work_path": _PATH})
    result = await adapter.retrieve(req, context())
    assert result[0].text == "synthetic document"
    assert [call[0] for call in session.calls] == ["fetch", "fetch_blob"]
    with pytest.raises(IQDenied):
        await adapter.retrieve(req.model_copy(update={"filters": {"work_path": "/me/drive/items/other/content"}}), context())
    assert broker.calls == ["work"]


@pytest.mark.asyncio
async def test_work_iq_policy_error_is_not_retried(monkeypatch):
    session = WorkSession(error=True)

    @asynccontextmanager
    async def transport(endpoint, token):
        yield session

    monkeypatch.setattr("accelerator_common.iq.work_iq.delegated_mcp", transport)
    adapter = WorkIQAdapter(token_broker=Broker(), approved_paths=(_PATH,))
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"work_path": _PATH})
    with pytest.raises(IQUnavailable, match="work_iq_tool_failed"):
        await adapter.retrieve(req, context())
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_fabric_mcp_tool_contract_with_unit_only_preflight_bypass(monkeypatch):
    calls = []
    tool = SimpleNamespace(name="approved_tool", inputSchema={
        "properties": {"question": {"type": "string"}}, "required": ["question"],
    }, annotations=SimpleNamespace(readOnlyHint=True))

    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[tool])

        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="synthetic result")])

    @asynccontextmanager
    async def transport(endpoint, token):
        assert endpoint.startswith("https://api.fabric.microsoft.com/v1/mcp/workspaces/")
        yield Session()

    monkeypatch.setattr("accelerator_common.iq.fabric_iq.delegated_mcp", transport)
    adapter = FabricIQAdapter(
        token_broker=Broker(), workspace_id=_TENANT, agent_id=_CLIENT,
        approved_workspace_id=_TENANT, approved_model_id=_USER,
        tool_name="approved_tool", question_argument="question",
    )
    monkeypatch.setattr(adapter, "preflight", lambda *_: None)
    req = IQRequest(query="review", corpus="finagent.fabric_data_agent", scope="session")
    result = await adapter.retrieve(req, context())
    assert result[0].text == "synthetic result"
    assert "generated response" in result[0].source_title
    assert calls == [("approved_tool", {"question": "review"})]
    tool.annotations.readOnlyHint = False
    with pytest.raises(IQUnavailable, match="fabric_tool_contract_changed"):
        await adapter.retrieve(req, context())
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_fabric_never_requests_a_token_without_published_source_verification():
    broker = Broker()
    adapter = FabricIQAdapter(
        token_broker=broker, workspace_id=_TENANT, agent_id=_CLIENT,
        approved_workspace_id=_TENANT, approved_model_id=_USER,
        tool_name="approved_tool", question_argument="question",
    )
    req = IQRequest(query="review", corpus="finagent.fabric_data_agent", scope="session")
    with pytest.raises(IQDenied, match="fabric_published_source_binding_unverified"):
        await adapter.retrieve(req, context())
    assert not broker.calls
    other_workspace = FabricIQAdapter(
        token_broker=broker, workspace_id=_CLIENT, agent_id=_CLIENT,
        approved_workspace_id=_TENANT, approved_model_id=_USER,
        tool_name="approved_tool", question_argument="question",
    )
    with pytest.raises(IQDenied, match="fabric_workspace_not_approved"):
        await other_workspace.retrieve(req, context())
    assert not broker.calls


@pytest.mark.asyncio
async def test_native_work_retrieval_requires_both_approvals_and_exact_scope(monkeypatch):
    scope = "https://tenant.sharepoint.com/sites/Research"
    broker, calls = Broker(), []
    hit = {
        "id": "h1", "markdown": "synthetic excerpt", "contentProtection": "allowed",
        "webUrl": f"{scope}/report.docx", "resourceId": "doc123",
        "resourceMetadata": {"document": {"title": "Report"}},
        "sensitivityLabel": {"displayName": "Confidential"},
    }

    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(
                name="retrieve",
                inputSchema={"properties": {"query": {}, "strategy": {}, "capabilities": {}}},
            )])

        async def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return SimpleNamespace(isError=False, structuredContent={
                "application/vnd.ms-workiq.retrieval": {"stoppedReason": "completed", "results": [hit]},
            })

    @asynccontextmanager
    async def transport(endpoint, supplied_token):
        assert endpoint == "https://workiq.svc.cloud.microsoft/mcp"
        yield Session()

    monkeypatch.setattr("accelerator_common.iq.work_iq_retrieval.delegated_mcp", transport)
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"work_url": scope})
    disabled = WorkIQRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, preview_enabled=True,
        preview_acceptance_id="preview-approval", privilege_exception_id=None,
    )
    with pytest.raises(IQDenied, match="work_retrieval_approval_required"):
        await disabled.retrieve(req, context())
    assert not broker.calls
    adapter = WorkIQRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, preview_enabled=True,
        preview_acceptance_id="preview-approval", privilege_exception_id="security-exception",
    )
    result = await adapter.retrieve(req, context())
    assert result[0].text == "synthetic excerpt"
    assert "Confidential" in result[0].source_title
    assert broker.calls == ["work_retrieval"]
    assert calls[0][0] == "retrieve"
    assert calls[0][1]["capabilities"] == [{
        "name": "OneDriveAndSharePoint", "items_by_url": [{"url": scope}],
    }]
    hit["webUrl"] = "https://tenant.sharepoint.com/sites/Other/report.docx"
    with pytest.raises(IQDenied, match="work_retrieval_scope_mismatch"):
        await adapter.retrieve(req, context())


@pytest.mark.asyncio
async def test_native_work_retrieval_denies_missing_content_protection(monkeypatch):
    scope = "https://tenant.sharepoint.com/sites/Research"

    class Session:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(
                name="retrieve", inputSchema={"properties": {"query": {}, "strategy": {}, "capabilities": {}}}
            )])

        async def call_tool(self, name, arguments):
            return SimpleNamespace(isError=False, structuredContent={
                "application/vnd.ms-workiq.retrieval": {
                    "stoppedReason": "completed",
                    "results": [{"markdown": "text", "webUrl": f"{scope}/file"}],
                },
            })

    @asynccontextmanager
    async def transport(endpoint, supplied_token):
        yield Session()

    monkeypatch.setattr("accelerator_common.iq.work_iq_retrieval.delegated_mcp", transport)
    adapter = WorkIQRetrievalAdapter(
        token_broker=Broker(), approved_scope_url=scope, preview_enabled=True,
        preview_acceptance_id="preview", privilege_exception_id="exception",
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"work_url": scope})
    with pytest.raises(IQDenied, match="work_content_protection_not_allowed"):
        await adapter.retrieve(req, context())


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [
    "https://tenant.sharepoint.com/sites/Research/Documents/FinAgent-SEC-Public-Test",
    "https://contoso.sharepoint.com/Shared%20Documents/FinAgent-IQ-Public-Test",
])
async def test_m365_copilot_retrieval_is_read_only_scoped_and_consent_gated(monkeypatch, scope):
    calls = []
    hit_url = [None]

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers, params):
            item_id = url.rsplit("/", 1)[-1]
            name = {"doc1": "filing.txt", "doc2": "excerpt.txt"}[item_id]
            calls.append(("get", item_id))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "id": item_id, "name": name, "webUrl": f"{scope}/{name}",
                    "parentReference": {"driveId": "b!test"}, "file": {},
                },
            )

        async def post(self, url, headers, json):
            calls.append(("post", url, json))
            name = "filing.txt" if "filing.txt" in json["filterExpression"] else "excerpt.txt"
            hit = {"webUrl": hit_url[0] or f"{scope}/{name}", "extracts": [{"text": "public excerpt"}],
                   "resourceMetadata": {"title": "Filing"}}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"retrievalHits": [hit]})

    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", Client)
    broker = Broker()
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    disabled = M365CopilotRetrievalAdapter(token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference=None)
    with pytest.raises(IQDenied, match="m365_retrieval_consent_required"):
        await disabled.retrieve(req, context())
    assert not broker.calls
    empty = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
    )
    with pytest.raises(IQDenied, match="m365_exact_documents_required"):
        await empty.retrieve(req, context())
    assert not broker.calls and not calls
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approved-read-scopes",
        approved_documents=_M365_DOCUMENTS,
    )
    results = await adapter.retrieve(req, context())
    assert len(results) == 2 and results[0].text == "public excerpt"
    posts = [call for call in calls if call[0] == "post"]
    assert [call[1] for call in posts] == ["https://graph.microsoft.com/v1.0/copilot/retrieval"] * 2
    assert [call[2]["filterExpression"] for call in posts] == [
        f'Path="{scope}/filing.txt" AND FileExtension="txt"',
        f'Path="{scope}/excerpt.txt" AND FileExtension="txt"',
    ]
    assert [call[1] for call in calls if call[0] == "get"] == ["doc1", "doc2", "doc1", "doc2"]
    assert broker.calls == ["m365_retrieval"]
    for unapproved in (
        scope + "-neighbor",
        scope.rsplit("/", 1)[0],
        scope.replace(".sharepoint.com", "-other.sharepoint.com"),
        scope + "/%2e%2e/other",
    ):
        with pytest.raises(IQDenied, match="m365_retrieval_scope_not_approved"):
            await adapter.retrieve(req.model_copy(update={"filters": {"m365_url": unapproved}}), context())
    with pytest.raises(IQDenied, match="m365_retrieval_scope_not_approved"):
        await adapter.retrieve(
            req.model_copy(update={"filters": {"m365_url": scope, "m365_item_id": "unknown"}}), context(),
        )
    assert broker.calls == ["m365_retrieval"]
    for unapproved in (
        scope + "-neighbor/filing.txt",
        scope.replace(".sharepoint.com", "-other.sharepoint.com") + "/filing.txt",
        scope + "/%2e%2e/other/filing.txt",
        scope + "/filing.txt.metadata.json",
        scope + "/unknown.txt",
    ):
        hit_url[0] = unapproved
        with pytest.raises(IQDenied, match="m365_retrieval_scope_mismatch"):
            await adapter.retrieve(req, context())


@pytest.mark.parametrize("bindings", [
    "[]",
    "not-json",
    json.dumps([{"drive_id": "b!test", "item_id": "../other", "name": "filing.txt"}]),
    json.dumps([{"drive_id": "b!test", "item_id": "doc1", "name": "../filing.txt"}]),
    json.dumps([{"drive_id": "b!test", "item_id": "doc1", "name": 'filing.txt" OR Path="other'}]),
    json.dumps([
        {"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"},
        {"drive_id": "b!test", "item_id": "doc1", "name": "excerpt.txt"},
    ]),
])
def test_m365_rejects_empty_or_unsafe_exact_document_bindings(bindings):
    with pytest.raises(ValueError, match="Invalid approved Microsoft 365 document bindings"):
        M365CopilotRetrievalAdapter(
            token_broker=Broker(), approved_scope_url="https://tenant.sharepoint.com/sites/Research/Documents/Folder",
            enabled=True, consent_reference="approval", approved_documents=bindings,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["id", "name", "drive", "url"])
async def test_m365_rejects_changed_document_binding_before_retrieval(monkeypatch, mismatch):
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    posts = []
    item = {
        "id": "doc1", "name": "filing.txt", "webUrl": f"{scope}/filing.txt",
        "parentReference": {"driveId": "b!test"}, "file": {},
    }
    if mismatch == "id":
        item["id"] = "unknown"
    elif mismatch == "name":
        item["name"] = "unknown.txt"
    elif mismatch == "drive":
        item["parentReference"] = {"driveId": "other"}
    else:
        item["webUrl"] = f"{scope}/filing.txt.metadata.json"

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers, params):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: item)

        async def post(self, url, headers, json):
            posts.append(True)

    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", Client)
    broker = Broker()
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    with pytest.raises(IQDenied, match="m365_document_binding_mismatch"):
        await adapter.retrieve(req, context())
    assert broker.calls == ["m365_retrieval"] and not posts


@pytest.mark.asyncio
async def test_m365_rechecks_document_binding_before_returning_any_passage(monkeypatch):
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    gets = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers, params):
            item_id = url.rsplit("/", 1)[-1]
            gets.append(item_id)
            name = {"doc1": "filing.txt", "doc2": "excerpt.txt"}[item_id]
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "id": "replaced" if len(gets) > 2 else item_id, "name": name,
                    "webUrl": f"{scope}/{name}", "parentReference": {"driveId": "b!test"}, "file": {},
                },
            )

        async def post(self, url, headers, json):
            name = "filing.txt" if "filing.txt" in json["filterExpression"] else "excerpt.txt"
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"retrievalHits": [{"webUrl": f"{scope}/{name}", "extracts": [{"text": "public"}]}]},
            )

    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", Client)
    adapter = M365CopilotRetrievalAdapter(
        token_broker=Broker(), approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    with pytest.raises(IQDenied, match="m365_document_binding_mismatch"):
        await adapter.retrieve(req, context())
    assert gets == ["doc1", "doc2", "doc1"]


@pytest.mark.asyncio
async def test_m365_rechecks_delegated_token_before_each_graph_call(monkeypatch):
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    calls = []

    class ExpiringBroker(Broker):
        def token_for(self, access, ctx, resource):
            calls.append("token")
            if len(calls) > 1:
                raise IQDenied("denied_acl", "delegated_token_expired")
            return super().token_for(access, ctx, resource)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers, params):
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "id": "doc1", "name": "filing.txt", "webUrl": f"{scope}/filing.txt",
                    "parentReference": {"driveId": "b!test"}, "file": {},
                },
            )

        async def post(self, url, headers, json):
            pytest.fail("Expired delegation must not reach retrieval")

    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", Client)
    adapter = M365CopilotRetrievalAdapter(
        token_broker=ExpiringBroker(), approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        await adapter.retrieve(req, context())
    assert calls == ["token", "token"]


def test_m365_retrieval_rejects_broad_or_injectable_scope():
    with pytest.raises(ValueError):
        M365CopilotRetrievalAdapter(
            token_broker=Broker(), approved_scope_url="https://tenant.sharepoint.com/sites/Research",
            enabled=True, consent_reference="approval",
        )
    with pytest.raises(ValueError):
        M365CopilotRetrievalAdapter(
            token_broker=Broker(), approved_scope_url='https://tenant.sharepoint.com/sites/Research/Docs/a%22OR',
            enabled=True, consent_reference="approval",
        )


@pytest.mark.parametrize("scope", [
    "https://contoso.sharepoint.com/",
    "https://contoso.sharepoint.com/Shared%20Documents",
    "https://contoso.sharepoint.com/Shared%20Documents/Forms",
    "https://contoso.sharepoint.com/Shared%20Documents/%2e%2e/other",
    "https://contoso.sharepoint.com/Shared%20Documents/%252e%252e/other",
    "https://contoso.sharepoint.com/Shared%20Documents/Folder%2fother",
    "https://contoso.sharepoint.com/Shared Documents/Folder",
    "https://contoso.sharepoint.com.evil.invalid/Shared%20Documents/Folder",
    "http://contoso.sharepoint.com/Shared%20Documents/Folder",
    "https://contoso.sharepoint.com/Shared%20Documents/Folder?x=1",
    "https://contoso.sharepoint.com/sites/Research",
    "https://contoso.sharepoint.com/custom-site/subsite",
])
def test_m365_root_scope_rejects_broad_unsafe_or_noncanonical_paths(scope):
    with pytest.raises(ValueError):
        M365CopilotRetrievalAdapter(
            token_broker=Broker(), approved_scope_url=scope, enabled=True, consent_reference="approval",
        )


@pytest.mark.parametrize("host", [
    'tenant" OR "other.sharepoint.com',
    'tenant"OR"other.sharepoint.com',
    "tenant%22OR%22other.sharepoint.com",
    "tenant..sharepoint.com",
    "-tenant.sharepoint.com",
    "tenant-.sharepoint.com",
    "tenant_.sharepoint.com",
    "tenan\u212a.sharepoint.com",
    f"{'a' * 64}.sharepoint.com",
    "tenant\\other.sharepoint.com",
    "tenant\n.sharepoint.com",
    "tenant.sharepoint.com:443@other.sharepoint.com",
    "tenant.sharepoint.com:0443",
    "tenant.sharepoint.com:80",
    "tenant.sharepoint.com:notaport",
    "tenant.sharepoint.com.",
    "tenant.sharepoint.com.evil.invalid",
    "[::1",
])
@pytest.mark.parametrize("path", [
    "/Shared%20Documents/FinAgent-IQ-Public-Test",
    "/sites/Research/Documents/SelectedFolder",
])
def test_malformed_configured_authority_is_rejected_before_broker_or_transport(monkeypatch, host, path):
    broker = Broker()
    transport = []
    monkeypatch.setattr(
        "accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient",
        lambda **kwargs: transport.append(True),
    )
    scope = f"https://{host}{path}"
    with pytest.raises(ValueError, match="invalid_sharepoint_scope_authority"):
        M365CopilotRetrievalAdapter(
            token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        )
    with pytest.raises(ValueError, match="invalid_sharepoint_scope_authority"):
        WorkIQRetrievalAdapter(
            token_broker=broker, approved_scope_url=scope, preview_enabled=True,
            preview_acceptance_id="preview", privilege_exception_id="exception",
        )
    assert not broker.calls and not transport


@pytest.mark.parametrize("scope", [
    "https://contoso.sharepoint.com/Shared%20Documents/FinAgent-IQ-Public-Test",
    "HTTPS://TENANT.sharepoint.com:443/sites/Research/Documents/SelectedFolder",
])
def test_canonical_sharepoint_authority_is_accepted(scope):
    M365CopilotRetrievalAdapter(
        token_broker=Broker(), approved_scope_url=scope, enabled=True, consent_reference="approval",
    )


@pytest.mark.asyncio
async def test_malformed_caller_url_still_fails_before_token_when_configuration_is_valid(monkeypatch):
    scope = "https://contoso.sharepoint.com/Shared%20Documents/FinAgent-IQ-Public-Test"
    malformed = 'https://tenant" OR "other.sharepoint.com/Shared%20Documents/FinAgent-IQ-Public-Test'
    broker = Broker()
    transport = []
    monkeypatch.setattr(
        "accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient",
        lambda **kwargs: transport.append(True),
    )
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=_M365_DOCUMENTS,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session",
                    filters={"m365_url": malformed})
    with pytest.raises(IQDenied, match="m365_retrieval_scope_not_approved"):
        await adapter.retrieve(req, context())
    assert not broker.calls and not transport
