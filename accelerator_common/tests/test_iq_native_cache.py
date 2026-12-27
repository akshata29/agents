"""Offline tests for request-bound, process-local native MSAL sessions."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import threading
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from accelerator_common.iq import (
    DataBoundary, IQCallContext, IQDenied, IQGateway, IQProvider, IQRequest, IQUnavailable, RunMode,
)
from accelerator_common.iq.delegation import DelegatedTokenBroker
from accelerator_common.iq.m365_copilot_retrieval import M365CopilotRetrievalAdapter
from accelerator_common.iq import native_cache as native_cache_module
from accelerator_common.iq.native_cache import NativePublicClientCache
from accelerator_common.observability.logging import install_msal_token_response_filter
from accelerator_common.settings.feature_flags import load_feature_flags

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TENANT = "11111111-1111-1111-1111-111111111111"
_CLIENT = "22222222-2222-2222-2222-222222222222"
_USER = "33333333-3333-3333-3333-333333333333"
_OTHER = "44444444-4444-4444-4444-444444444444"


def _context(*, tenant: str = _TENANT, user: str = _USER, client: str = _CLIENT, run: str = "run") -> IQCallContext:
    assertion = jwt.encode({
        "iss": f"https://login.microsoftonline.com/{tenant}/v2.0", "aud": client,
        "tid": tenant, "oid": user, "appid": client, "scp": "access_as_user", "exp": int(time.time()) + 3600,
    }, _PRIVATE, algorithm="RS256")
    return IQCallContext(
        accelerator="finagent", session_id="session", run_id=run, run_mode=RunMode.INTERACTIVE,
        tenant_id=tenant, principal_oid=user, principal_hash="a" * 64, user_assertion=SecretStr(assertion),
        max_boundary=DataBoundary.M365_BOUNDARY, allow_external_boundary=True,
    )


class _Jwks:
    def get_signing_key_from_jwt(self, value):
        return SimpleNamespace(key=_PRIVATE.public_key())


def _broker(cache, *, tenant=_TENANT, client=_CLIENT):
    return DelegatedTokenBroker(
        tenant_id=tenant, client_id=client, inbound_audiences=(client,), jwks=_Jwks(),
        local_public_client=True, allow_m365_retrieval=True, native_public_client_cache=cache,
    )


@pytest.fixture
def sdk(monkeypatch):
    import msal

    state = SimpleNamespace(
        instances=[], interactive=[], silent=[], detailed=[], next_users=[], silent_override=None,
        detailed_result=None, interactive_entered=None, interactive_release=None, closed=threading.Event(),
    )

    def resource(scopes):
        return "work" if "workiq" in scopes[0] else "graph"

    def scope_text(kind):
        return "WorkIQ.Read" if kind == "work" else "Files.Read.All Sites.Read.All"

    class Public:
        def __init__(self, client_id, **kwargs):
            self.client_id = client_id
            self.tenant = kwargs["authority"].rsplit("/", 1)[-1]
            self.token_cache = kwargs["token_cache"]
            self.accounts = []
            self.tokens = {}
            self.http_client = SimpleNamespace(close=lambda: state.closed.set())
            state.instances.append(self)
            assert type(self.token_cache) is msal.TokenCache
            assert kwargs["timeout"] == 30

        def get_accounts(self):
            return list(self.accounts)

        def acquire_token_interactive(self, *, scopes, prompt, timeout):
            state.interactive.append((resource(scopes), prompt, timeout))
            if state.interactive_entered is not None:
                state.interactive_entered.set()
                state.interactive_release.wait(5)
            user = state.next_users.pop(0) if state.next_users else _USER
            self.accounts = [{
                "local_account_id": user, "realm": self.tenant,
                "home_account_id": f"home-{user}-{self.tenant}",
            }]
            kind = resource(scopes)
            bearer = f"opaque-unit-{kind}-{user}"
            self.tokens[kind] = bearer
            identity = jwt.encode({
                "iss": f"https://login.microsoftonline.com/{self.tenant}/v2.0", "aud": self.client_id,
                "tid": self.tenant, "oid": user, "nonce": "unit-nonce", "exp": int(time.time()) + 3600,
            }, _PRIVATE, algorithm="RS256")
            return {
                "access_token": bearer, "token_type": "Bearer", "expires_in": 3600, "scope": scope_text(kind),
                "id_token": identity, "id_token_claims": {"nonce": "unit-nonce"},
            }

        def acquire_token_silent(self, *, scopes, account):
            kind = resource(scopes)
            state.silent.append(kind)
            if state.silent_override is not None:
                return state.silent_override(kind)
            if kind in self.tokens:
                return {"access_token": self.tokens[kind], "token_type": "Bearer", "expires_in": 3600}
            bearer = f"opaque-unit-{kind}-{account['local_account_id']}"
            self.tokens[kind] = bearer
            return {"access_token": bearer, "token_type": "Bearer", "expires_in": 3600, "scope": scope_text(kind)}

        def acquire_token_silent_with_error(self, *, scopes, account):
            state.detailed.append(resource(scopes))
            return state.detailed_result

    monkeypatch.setattr(msal, "PublicClientApplication", Public)
    monkeypatch.setattr(msal, "SerializableTokenCache", lambda: pytest.fail("A persistent cache must not be used"))
    return state


@pytest.mark.asyncio
async def test_same_user_reuses_one_client_for_silent_work_and_graph(sdk, caplog):
    caplog.set_level(logging.DEBUG)
    cache = NativePublicClientCache()
    first, second = _broker(cache), _broker(cache)
    ctx1, ctx2 = _context(run="first"), _context(run="second")
    work = await first.get_token(ctx1, "work")
    graph = await second.get_token(ctx2, "m365_retrieval")
    work_again = await second.get_token(ctx2, "work")
    assert len(sdk.instances) == 1
    assert sdk.interactive == [("work", "select_account", 600)]
    assert sdk.silent == ["graph", "work"]
    assert first.token_for(work, ctx1, "work").startswith("opaque-unit-work")
    assert second.token_for(graph, ctx2, "m365_retrieval").startswith("opaque-unit-graph")
    assert second.token_for(work_again, ctx2, "work").startswith("opaque-unit-work")
    with pytest.raises(IQDenied, match="delegated_token_context_mismatch"):
        second.token_for(work_again, ctx1, "work")
    assert "opaque-unit-" not in caplog.text and "unit-nonce" not in caplog.text
    cache.clear()


@pytest.mark.asyncio
async def test_sessions_are_isolated_by_user_tenant_and_client(sdk):
    cache = NativePublicClientCache()
    cases = [
        (_TENANT, _USER, _CLIENT),
        (_TENANT, _OTHER, _CLIENT),
        ("55555555-5555-5555-5555-555555555555", _USER, _CLIENT),
        (_TENANT, _USER, "66666666-6666-6666-6666-666666666666"),
    ]
    for tenant, user, client in cases:
        sdk.next_users.append(user)
        broker = _broker(cache, tenant=tenant, client=client)
        assert await broker.get_token(_context(tenant=tenant, user=user, client=client), "work")
    assert len(sdk.instances) == 4 and len(sdk.interactive) == 4 and not sdk.silent
    cache.clear()


@pytest.mark.asyncio
async def test_concurrent_same_user_requests_share_one_interactive_acquisition(sdk):
    cache = NativePublicClientCache()
    sdk.interactive_entered, sdk.interactive_release = threading.Event(), threading.Event()
    tasks = [
        asyncio.create_task(_broker(cache).get_token(_context(run=f"run-{index}"), "work"))
        for index in range(5)
    ]
    try:
        assert await asyncio.to_thread(sdk.interactive_entered.wait, 3)
    finally:
        sdk.interactive_release.set()
    assert len(await asyncio.gather(*tasks)) == 5
    assert len(sdk.instances) == 1 and len(sdk.interactive) == 1 and sdk.silent == ["work"] * 4
    cache.clear()


@pytest.mark.asyncio
async def test_unmatched_account_and_unattested_silent_token_fail_closed(sdk, caplog):
    caplog.set_level(logging.DEBUG)
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    sdk.instances[0].accounts[0]["local_account_id"] = _OTHER
    with pytest.raises(IQDenied, match="native_account_mismatch"):
        await broker.get_token(ctx, "work")
    assert len(sdk.interactive) == 1

    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: {
        "access_token": "opaque-unit-unattested", "token_type": "Bearer", "expires_in": 3600,
    }
    with pytest.raises(IQDenied, match="delegated_scope_metadata_missing"):
        await broker.get_token(ctx, "m365_retrieval")
    assert "opaque-unit-unattested" not in caplog.text
    cache.clear()


@pytest.mark.asyncio
async def test_silent_refresh_rejects_a_different_signed_user(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    other_identity = jwt.encode({
        "iss": f"https://login.microsoftonline.com/{_TENANT}/v2.0", "aud": _CLIENT,
        "tid": _TENANT, "oid": _OTHER, "exp": int(time.time()) + 3600,
    }, _PRIVATE, algorithm="RS256")
    sdk.silent_override = lambda kind: {
        "access_token": "opaque-unit-graph", "token_type": "Bearer", "expires_in": 3600,
        "scope": "Files.Read.All Sites.Read.All", "id_token": other_identity, "id_token_claims": {},
    }
    with pytest.raises(IQDenied, match="delegated_identity_or_scope_mismatch"):
        await broker.get_token(ctx, "m365_retrieval")
    assert len(sdk.interactive) == 1
    cache.clear()


@pytest.mark.asyncio
async def test_silent_refresh_rejects_unapproved_extra_service_scope(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: {
        "access_token": "opaque-unit-graph", "token_type": "Bearer", "expires_in": 3600,
        "scope": "Files.Read.All Sites.Read.All Mail.Read",
    }
    with pytest.raises(IQDenied, match="delegated_scope_not_approved"):
        await broker.get_token(ctx, "m365_retrieval")
    assert len(sdk.interactive) == 1
    cache.clear()


@pytest.mark.asyncio
async def test_expired_silent_token_is_denied_without_interactive_retry(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: {
        "access_token": "opaque-unit-graph", "token_type": "Bearer", "expires_in": 10,
        "scope": "Files.Read.All Sites.Read.All",
    }
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        await broker.get_token(ctx, "m365_retrieval")
    assert len(sdk.interactive) == 1
    cache.clear()


@pytest.mark.asyncio
async def test_silent_error_does_not_open_a_browser_and_consent_fallback_is_once(sdk, caplog):
    caplog.set_level(logging.WARNING)
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: None
    sdk.detailed_result = {"error": "server_error", "error_description": "opaque-unit-secret"}
    with pytest.raises(IQUnavailable, match="delegated_exchange_unavailable"):
        await broker.get_token(ctx, "m365_retrieval")
    assert len(sdk.interactive) == 1 and "opaque-unit-secret" not in caplog.text

    sdk.silent_override = None
    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: None
    sdk.detailed_result = {"error": "consent_required"}
    await broker.get_token(ctx, "m365_retrieval")
    assert [entry[0] for entry in sdk.interactive] == ["work", "work", "graph"]
    assert sdk.detailed == ["graph", "graph"]
    cache.clear()


@pytest.mark.asyncio
async def test_missing_silent_cache_falls_back_to_one_interactive_call(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    await broker.get_token(ctx, "work")
    sdk.silent_override = lambda kind: None
    sdk.detailed_result = None
    await broker.get_token(ctx, "m365_retrieval")
    assert [entry[0] for entry in sdk.interactive] == ["work", "graph"]
    assert sdk.silent == ["graph"] and sdk.detailed == ["graph"]
    cache.clear()


@pytest.mark.asyncio
async def test_missing_sdk_account_falls_back_to_one_new_interactive_call(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    previous = await broker.get_token(ctx, "work")
    sdk.instances[0].accounts = []
    await broker.get_token(ctx, "m365_retrieval")
    assert len(sdk.instances) == 2
    assert [entry[0] for entry in sdk.interactive] == ["work", "graph"]
    assert not sdk.silent
    with pytest.raises(IQDenied, match="native_session_interrupted"):
        broker.token_for(previous, ctx, "work")
    cache.clear()


@pytest.mark.asyncio
async def test_expired_identity_reauthenticates_and_shutdown_revokes_issued_tokens(sdk):
    cache = NativePublicClientCache()
    broker, ctx = _broker(cache), _context()
    access = await broker.get_token(ctx, "work")
    session = next(iter(cache._sessions.values()))
    session.identity_expires_on = time.time() - 1
    await broker.get_token(ctx, "work")
    assert len(sdk.instances) == 2 and len(sdk.interactive) == 2
    cache.clear()
    with pytest.raises(IQDenied, match="native_session_interrupted"):
        broker.token_for(access, ctx, "work")


@pytest.mark.asyncio
async def test_cancelled_interactive_call_discards_late_session_and_token(sdk, monkeypatch):
    cache = NativePublicClientCache()
    sdk.interactive_entered, sdk.interactive_release = threading.Event(), threading.Event()
    broker = _broker(cache)
    graph_calls = []
    audits = []

    class Evidence:
        async def write_audit(self, record):
            audits.append(record)

        async def write_citations(self, citations):
            pytest.fail("A cancelled request cannot write citations")

    class Safety:
        async def redact(self, text):
            return text

        async def screen(self, query, passages):
            pytest.fail("A cancelled request cannot screen source passages")

    def graph_transport(**kwargs):
        graph_calls.append(True)
        raise AssertionError("A cancelled request cannot reach Graph")

    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", graph_transport)
    scope = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    adapter = M365CopilotRetrievalAdapter(
        token_broker=broker, approved_scope_url=scope, enabled=True, consent_reference="approval",
        approved_documents=json.dumps([{"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"}]),
    )
    flags = load_feature_flags({
        "ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "local", "IQ_WORK_ENABLED": "true",
        "IQ_WORK_BOUNDARY_SIGNOFF": "true", "IQ_M365_RETRIEVAL_ENABLED": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    })
    gateway = IQGateway(flags=flags, providers={IQProvider.WORK_IQ: adapter}, safety=Safety(), evidence=Evidence())
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": scope})
    task = asyncio.create_task(gateway.retrieve(IQProvider.WORK_IQ, req, _context()))
    try:
        assert await asyncio.to_thread(sdk.interactive_entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        sdk.interactive_release.set()
    assert await asyncio.to_thread(sdk.closed.wait, 3)
    assert not cache._sessions and not graph_calls
    assert len(audits) == 1 and audits[0]["denial_reason_code"] == "interrupted"


@pytest.mark.asyncio
async def test_cancelling_a_queued_request_does_not_cancel_another_user_request(sdk):
    cache = NativePublicClientCache()
    sdk.interactive_entered, sdk.interactive_release = threading.Event(), threading.Event()
    first = asyncio.create_task(_broker(cache).get_token(_context(run="first"), "work"))
    try:
        assert await asyncio.to_thread(sdk.interactive_entered.wait, 3)
        second = asyncio.create_task(_broker(cache).get_token(_context(run="second"), "work"))
        for _ in range(100):
            if next(iter(cache._sessions.values())).active == 2:
                break
            await asyncio.sleep(.01)
        assert next(iter(cache._sessions.values())).active == 2
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    finally:
        sdk.interactive_release.set()
    assert await first
    assert await _broker(cache).get_token(_context(run="third"), "work")
    assert len(sdk.instances) == 1 and len(sdk.interactive) == 1
    cache.clear()


@pytest.mark.asyncio
async def test_queued_request_with_expired_assertion_never_opens_another_exchange(sdk, monkeypatch):
    cache = NativePublicClientCache()
    sdk.interactive_entered, sdk.interactive_release = threading.Event(), threading.Event()
    start = int(time.time())
    short_assertion = jwt.encode({
        "iss": f"https://login.microsoftonline.com/{_TENANT}/v2.0", "aud": _CLIENT,
        "tid": _TENANT, "oid": _USER, "appid": _CLIENT, "scp": "access_as_user", "exp": start + 60,
    }, _PRIVATE, algorithm="RS256")
    first = asyncio.create_task(_broker(cache).get_token(_context(run="first"), "work"))
    try:
        assert await asyncio.to_thread(sdk.interactive_entered.wait, 3)
        short_ctx = _context(run="second").model_copy(update={"user_assertion": SecretStr(short_assertion)})
        second = asyncio.create_task(_broker(cache).get_token(short_ctx, "work"))
        for _ in range(100):
            if next(iter(cache._sessions.values())).active == 2:
                break
            await asyncio.sleep(.01)
        assert next(iter(cache._sessions.values())).active == 2
        monkeypatch.setattr("accelerator_common.iq.delegation.time.time", lambda: start + 61)
    finally:
        sdk.interactive_release.set()
    assert await first
    with pytest.raises(IQDenied, match="delegated_token_expired"):
        await second
    assert len(sdk.interactive) == 1 and not sdk.silent
    cache.clear()


def test_cache_capacity_never_evicts_an_active_user(monkeypatch):
    monkeypatch.setattr(native_cache_module, "_MAX_USERS", 1)
    cache = NativePublicClientCache()
    first = cache.checkout(("tenant", "user1", "client"))
    with pytest.raises(IQUnavailable, match="native_session_capacity_exceeded"):
        cache.checkout(("tenant", "user2", "client"))
    cache.release(first)
    second = cache.checkout(("tenant", "user2", "client"))
    assert first.revoked.is_set() and not second.revoked.is_set()
    cache.release(second)
    cache.clear()


def test_installed_msal_in_memory_cache_exposes_account_and_silent_result_without_scope():
    import msal
    import requests

    endpoint = f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token"

    class Http:
        def get(self, url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response._content = json.dumps({
                "authorization_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/authorize",
                "token_endpoint": endpoint,
                "issuer": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
            }).encode("utf-8")
            return response

        def post(self, url, **kwargs):
            pytest.fail("A valid cached access token must not trigger a network refresh")

    identity = jwt.encode({
        "iss": f"https://login.microsoftonline.com/{_TENANT}/v2.0", "aud": _CLIENT,
        "tid": _TENANT, "oid": _USER, "nonce": "unit-nonce", "exp": int(time.time()) + 3600,
    }, _PRIVATE, algorithm="RS256")
    client_info = base64.urlsafe_b64encode(json.dumps({"uid": _USER, "utid": _TENANT}).encode()).decode().rstrip("=")
    scope = "api://workiq.svc.cloud.microsoft/WorkIQ.Read"
    token_cache = msal.TokenCache()
    token_cache.add({
        "client_id": _CLIENT, "environment": "login.microsoftonline.com", "token_endpoint": endpoint,
        "grant_type": "authorization_code", "scope": [scope], "data": {},
        "response": {
            "access_token": "opaque-unit-msal", "token_type": "Bearer", "expires_in": 3600,
            "id_token": identity, "client_info": client_info,
        },
    })
    app = msal.PublicClientApplication(
        _CLIENT, authority=f"https://login.microsoftonline.com/{_TENANT}", token_cache=token_cache,
        http_client=Http(), instance_discovery=False,
    )
    accounts = app.get_accounts()
    assert len(accounts) == 1 and accounts[0]["local_account_id"] == _USER and accounts[0]["realm"] == _TENANT
    result = app.acquire_token_silent(scopes=[scope], account=accounts[0])
    assert result["access_token"] == "opaque-unit-msal"
    assert "scope" not in result and "id_token" not in result


@pytest.mark.parametrize("propagate", [True, False])
def test_installed_msal_refresh_failure_is_sanitized_at_source(monkeypatch, propagate):
    import msal
    import requests

    leaf = logging.getLogger("msal.application")
    parent = logging.getLogger("msal")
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
        monkeypatch.setattr(logger, "handlers", [handler])
        monkeypatch.setattr(logger, "filters", [])
        monkeypatch.setattr(logger, "level", logging.DEBUG)
        monkeypatch.setattr(logger, "_cache", {})
        if logger is not root:
            monkeypatch.setattr(logger, "propagate", propagate if logger is leaf else True)
        captures.append((stream, handler))
    install_msal_token_response_filter()
    endpoint = f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/token"
    posts = []

    class Http:
        def get(self, url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response._content = json.dumps({
                "authorization_endpoint": f"https://login.microsoftonline.com/{_TENANT}/oauth2/v2.0/authorize",
                "token_endpoint": endpoint,
                "issuer": f"https://login.microsoftonline.com/{_TENANT}/v2.0",
            }).encode("utf-8")
            return response

        def post(self, url, **kwargs):
            posts.append(True)
            response = requests.Response()
            response.status_code = 400
            response.url = url
            response._content = json.dumps({
                "error": "invalid_grant", "error_description": "opaque-unit-refresh-secret unit-authcode-canary",
            }).encode("utf-8")
            return response

    identity = jwt.encode({
        "iss": f"https://login.microsoftonline.com/{_TENANT}/v2.0", "aud": _CLIENT,
        "tid": _TENANT, "oid": _USER, "nonce": "unit-nonce", "exp": int(time.time()) + 3600,
    }, _PRIVATE, algorithm="RS256")
    client_info = base64.urlsafe_b64encode(json.dumps({"uid": _USER, "utid": _TENANT}).encode()).decode().rstrip("=")
    token_cache = msal.TokenCache()
    token_cache.add({
        "client_id": _CLIENT, "environment": "login.microsoftonline.com", "token_endpoint": endpoint,
        "grant_type": "authorization_code", "scope": ["api://workiq.svc.cloud.microsoft/WorkIQ.Read"], "data": {},
        "response": {
            "access_token": "opaque-unit-original", "refresh_token": "opaque-unit-refresh-secret",
            "token_type": "Bearer", "expires_in": 3600, "id_token": identity, "client_info": client_info,
        },
    })
    app = msal.PublicClientApplication(
        _CLIENT, authority=f"https://login.microsoftonline.com/{_TENANT}", token_cache=token_cache,
        http_client=Http(), instance_discovery=False,
    )
    assert app.acquire_token_silent(
        scopes=["https://graph.microsoft.com/Files.Read.All"], account=app.get_accounts()[0],
    ) is None
    assert posts
    for index, (stream, handler) in enumerate(captures):
        text = stream.getvalue() + repr(handler.snapshots)
        assert "opaque-unit-refresh-secret" not in text and "unit-authcode-canary" not in text
        if index == 0 or propagate:
            assert "msal.silent_refresh_failed" in text
