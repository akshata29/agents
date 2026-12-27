"""Audit identity uses a validated Key Vault reference without plaintext fallback."""

from __future__ import annotations

import base64
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from accelerator_common.iq import IQDenied, IQProvider, IQRequest, IQUnavailable
from accelerator_common.settings.feature_flags import load_feature_flags
from app.infra.settings import Settings
from app.services import iq_runtime


@pytest.mark.asyncio
async def test_key_vault_reference_precedes_plaintext_and_hashes_identity(monkeypatch):
    seen = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers):
            seen.append((url, headers))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"value": "a" * 40},
            )

    monkeypatch.setattr(iq_runtime.httpx, "AsyncClient", Client)
    credential = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token="unit-token")))
    settings = Settings(
        _env_file=None,
        IQ_PRINCIPAL_HMAC_SECRET_URI="https://example.vault.azure.net/secrets/iq-audit",
        IQ_PRINCIPAL_HMAC_SECRET="b" * 40,
    )
    digest = await iq_runtime.principal_hash(settings, "tenant", "user", credential)
    assert len(digest) == 64
    assert seen[0][0].endswith("/secrets/iq-audit?api-version=7.4")
    credential.get_token.assert_awaited_once_with("https://vault.azure.net/.default")


@pytest.mark.asyncio
async def test_bad_key_vault_reference_never_falls_back_to_plaintext():
    credential = SimpleNamespace(get_token=AsyncMock())
    settings = Settings(
        _env_file=None,
        IQ_PRINCIPAL_HMAC_SECRET_URI="https://example.invalid/secrets/iq-audit",
        IQ_PRINCIPAL_HMAC_SECRET="b" * 40,
    )
    with pytest.raises(IQUnavailable, match="audit_key_reference_invalid"):
        await iq_runtime.principal_hash(settings, "tenant", "user", credential)
    credential.get_token.assert_not_awaited()


def test_broker_keeps_only_the_api_audience_and_preserves_caller_restrictions(monkeypatch):
    api_client = "22222222-2222-2222-2222-222222222222"
    caller_app = "44444444-4444-4444-4444-444444444444"
    monkeypatch.setattr(iq_runtime, "load_auth_environment", lambda: {
        "AZURE_TENANT_ID": "11111111-1111-1111-1111-111111111111",
        "AUTH_AUDIENCES": f"{api_client},api://{api_client},other-api",
        "AUTH_ALLOWED_APP_IDS": caller_app,
    })
    seen = {}
    monkeypatch.setattr(iq_runtime, "DelegatedTokenBroker", lambda **kwargs: seen.update(kwargs) or object())
    settings = Settings(_env_file=None, IQ_OBO_CLIENT_ID=api_client)
    iq_runtime._broker(settings, flags=load_feature_flags({}))
    assert seen["inbound_audiences"] == (api_client, f"api://{api_client}")
    assert seen["inbound_allowed_app_ids"] == (caller_app,)

    monkeypatch.setattr(iq_runtime, "load_auth_environment", lambda: {
        "AZURE_TENANT_ID": "11111111-1111-1111-1111-111111111111",
        "AUTH_AUDIENCES": "other-api",
    })
    with pytest.raises(IQUnavailable, match="delegated_exchange_audience_mismatch"):
        iq_runtime._broker(settings, flags=load_feature_flags({}))


def test_local_runtime_reuses_process_cache_but_hosted_broker_does_not(monkeypatch):
    api_client = "22222222-2222-2222-2222-222222222222"
    monkeypatch.setattr(iq_runtime, "load_auth_environment", lambda: {
        "AZURE_TENANT_ID": "11111111-1111-1111-1111-111111111111",
        "AUTH_AUDIENCES": api_client,
    })
    seen = []
    monkeypatch.setattr(iq_runtime, "DelegatedTokenBroker", lambda **kwargs: seen.append(kwargs) or object())
    local = Settings(
        _env_file=None, IQ_OBO_CLIENT_ID=api_client, IQ_LOCAL_PUBLIC_CLIENT_ENABLED=True,
        IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved", BACKEND_HOST="127.0.0.1",
    )
    local_flags = load_feature_flags({"ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "local"})
    iq_runtime._broker(local, flags=local_flags)
    iq_runtime._broker(local, flags=local_flags)
    iq_runtime._broker(Settings(_env_file=None, IQ_OBO_CLIENT_ID=api_client), flags=load_feature_flags({}))
    assert seen[0]["native_public_client_cache"] is seen[1]["native_public_client_cache"]
    assert seen[0]["native_public_client_cache"] is not None
    assert seen[2]["native_public_client_cache"] is None


@pytest.mark.asyncio
async def test_runtime_keeps_fabric_bound_to_the_approved_market_workspace_and_model(monkeypatch):
    seen = []

    class Store:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Gateway:
        def __init__(self, *, providers, **kwargs):
            self.adapter = providers[IQProvider.FABRIC_IQ]
            seen.append(self.adapter.approved_source)

        async def retrieve(self, provider, req, ctx):
            self.adapter.preflight(req, ctx)

    credential = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(iq_runtime, "build_async_credential", lambda **kwargs: credential)
    monkeypatch.setattr(iq_runtime, "principal_hash", AsyncMock(return_value="a" * 64))
    monkeypatch.setattr(iq_runtime, "CosmosStore", Store)
    monkeypatch.setattr(iq_runtime, "IQGateway", Gateway)
    monkeypatch.setattr(iq_runtime, "_broker", lambda *args, **kwargs: object())
    settings = Settings(
        _env_file=None, COSMOSDB_ENDPOINT="https://example.documents.azure.com",
        IQ_CITATIONS_CONTAINER="iq_citations",
        IQ_FABRIC_WORKSPACE_ID="11111111-1111-1111-1111-111111111111",
        IQ_FABRIC_AGENT_ID="22222222-2222-2222-2222-222222222222",
        IQ_FABRIC_APPROVED_WORKSPACE_ID="33333333-3333-3333-3333-333333333333",
        IQ_FABRIC_APPROVED_MODEL_ID="44444444-4444-4444-4444-444444444444",
        IQ_FABRIC_TOOL_NAME="query", IQ_FABRIC_QUESTION_ARGUMENT="question",
    )
    req = IQRequest(query="review", corpus="finagent.fabric_data_agent", scope="session")
    with pytest.raises(IQDenied, match="fabric_workspace_not_approved"):
        await iq_runtime.execute_iq(
            settings=settings, flags=load_feature_flags({
                "IQ_FABRIC_ENABLED": "true",
                "IQ_FABRIC_BOUNDARY_SIGNOFF": "true",
                "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
            }),
            provider=IQProvider.FABRIC_IQ, req=req, session_id="s", run_id="r",
            tenant="tenant", oid="user", assertion="unit-token",
        )
    assert seen == [(
        "33333333-3333-3333-3333-333333333333",
        "44444444-4444-4444-4444-444444444444",
    )]
    credential.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_passes_exact_m365_document_bindings_to_adapter(monkeypatch):
    seen = []

    class Store:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Gateway:
        def __init__(self, *, providers, **kwargs):
            self.adapter = providers[IQProvider.WORK_IQ]
            seen.extend(self.adapter._documents)

        async def retrieve(self, provider, req, ctx):
            self.adapter.preflight(req, ctx)

    credential = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(iq_runtime, "build_async_credential", lambda **kwargs: credential)
    monkeypatch.setattr(iq_runtime, "principal_hash", AsyncMock(return_value="a" * 64))
    monkeypatch.setattr(iq_runtime, "CosmosStore", Store)
    monkeypatch.setattr(iq_runtime, "IQGateway", Gateway)
    monkeypatch.setattr(iq_runtime, "_broker", lambda *args, **kwargs: object())
    folder = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    bindings = json.dumps([
        {"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"},
        {"drive_id": "b!test", "item_id": "doc2", "name": "excerpt.txt"},
    ])
    settings = Settings(
        _env_file=None, COSMOSDB_ENDPOINT="https://example.documents.azure.com",
        IQ_CITATIONS_CONTAINER="iq_citations", IQ_M365_RETRIEVAL_SCOPE_URL=folder,
        IQ_M365_RETRIEVAL_CONSENT_REF="approved", IQ_M365_RETRIEVAL_APPROVED_DOCUMENTS=bindings,
    )
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": folder})
    await iq_runtime.execute_iq(
        settings=settings, flags=load_feature_flags({
            "IQ_WORK_ENABLED": "true", "IQ_M365_RETRIEVAL_ENABLED": "true",
            "IQ_WORK_BOUNDARY_SIGNOFF": "true", "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
        }),
        provider=IQProvider.WORK_IQ, req=req, session_id="s", run_id="r",
        tenant="tenant", oid="user", assertion="unit-token",
    )
    assert seen == [("b!test", "doc1", "filing.txt"), ("b!test", "doc2", "excerpt.txt")]
    credential.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_gateway_reuses_installed_msal_cache_without_another_prompt(monkeypatch, caplog):
    import msal
    import requests

    tenant = "11111111-1111-1111-1111-111111111111"
    client_id = "22222222-2222-2222-2222-222222222222"
    user = "33333333-3333-3333-3333-333333333333"
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    issuer = f"https://login.microsoftonline.com/{tenant}/v2.0"
    token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    folder = "https://tenant.sharepoint.com/sites/Research/Documents/Folder"
    scopes = ["https://graph.microsoft.com/Files.Read.All", "https://graph.microsoft.com/Sites.Read.All"]
    bindings = json.dumps([
        {"drive_id": "b!test", "item_id": "doc1", "name": "filing.txt"},
        {"drive_id": "b!test", "item_id": "doc2", "name": "excerpt.txt"},
    ])
    assertion = jwt.encode({
        "iss": issuer, "aud": client_id, "tid": tenant, "oid": user,
        "appid": client_id, "scp": "access_as_user", "exp": int(time.time()) + 3600,
    }, private, algorithm="RS256")
    identity = jwt.encode({
        "iss": issuer, "aud": client_id, "tid": tenant, "oid": user,
        "nonce": "unit-nonce", "exp": int(time.time()) + 3600,
    }, private, algorithm="RS256")
    client_info = base64.urlsafe_b64encode(json.dumps({"uid": user, "utid": tenant}).encode()).decode().rstrip("=")
    sdk_calls = []
    audits, citations = [], []

    class Jwks:
        def get_signing_key_from_jwt(self, value):
            return SimpleNamespace(key=private.public_key())

    class Discovery:
        def get(self, url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response._content = json.dumps({
                "authorization_endpoint": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
                "token_endpoint": token_url, "issuer": issuer,
            }).encode("utf-8")
            return response

        def post(self, url, **kwargs):
            sdk_calls.append("refresh")
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response._content = json.dumps({
                "access_token": "opaque-unit-work-token", "token_type": "Bearer", "expires_in": 3600,
                "scope": "api://workiq.svc.cloud.microsoft/WorkIQ.Read", "client_info": client_info,
            }).encode("utf-8")
            return response

    real_application = msal.PublicClientApplication
    real_silent = real_application.acquire_token_silent

    def offline_application(cid, **kwargs):
        return real_application(cid, http_client=Discovery(), instance_discovery=False, **kwargs)

    def interactive(self, *, scopes, **kwargs):
        sdk_calls.append("interactive")
        response = {
            "access_token": "opaque-unit-msal-token", "token_type": "Bearer", "expires_in": 3600,
            "scope": " ".join(scopes), "id_token": identity,
            "id_token_claims": {"nonce": "unit-nonce", "tid": tenant, "oid": user},
            "client_info": client_info, "refresh_token": "opaque-unit-refresh",
        }
        self.token_cache.add({
            "client_id": client_id, "environment": "login.microsoftonline.com", "token_endpoint": token_url,
            "grant_type": "authorization_code", "scope": scopes, "data": {}, "response": response,
        })
        return response

    def silent(self, *, scopes, account):
        sdk_calls.append("silent")
        return real_silent(self, scopes=scopes, account=account)

    class Store:
        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def upsert(self, container, item):
            audits.append(item)

        async def create(self, container, item):
            citations.append(item)

    class Safety:
        def __init__(self, **kwargs):
            pass

        async def redact(self, text):
            return text

        async def screen(self, query, passages):
            pass

    class Graph:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers, params):
            item_id = url.rsplit("/", 1)[-1]
            name = {"doc1": "filing.txt", "doc2": "excerpt.txt"}[item_id]
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "id": item_id, "name": name, "webUrl": f"{folder}/{name}",
                    "parentReference": {"driveId": "b!test"}, "file": {},
                },
            )

        async def post(self, url, headers, json):
            name = "filing.txt" if "filing.txt" in json["filterExpression"] else "excerpt.txt"
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"retrievalHits": [{
                    "webUrl": f"{folder}/{name}", "extracts": [{"text": "synthetic excerpt"}],
                }]},
            )

    class WorkSession:
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in ("fetch", "fetch_blob")])

        async def call_tool(self, name, arguments):
            if name == "fetch":
                return SimpleNamespace(isError=False, structuredContent={
                    "results": [{"statusCode": 200, "data": {
                        "id": "doc1", "name": "filing.txt", "webUrl": f"{folder}/filing.txt",
                    }}],
                })
            data = b"synthetic work excerpt"
            return SimpleNamespace(isError=False, structuredContent={
                "statusCode": 200, "contentType": "text/plain", "sizeBytes": len(data),
                "base64Content": base64.b64encode(data).decode(),
            })

    @asynccontextmanager
    async def work_transport(endpoint, token):
        assert token == "opaque-unit-work-token"
        yield WorkSession()

    monkeypatch.setattr(real_application, "acquire_token_interactive", interactive)
    monkeypatch.setattr(real_application, "acquire_token_silent", silent)
    monkeypatch.setattr(msal, "PublicClientApplication", offline_application)
    monkeypatch.setattr(msal, "SerializableTokenCache", lambda: pytest.fail("A persistent cache must not be used"))
    monkeypatch.setattr("accelerator_common.iq.delegation.build_jwks_client", lambda config: Jwks())
    monkeypatch.setattr(iq_runtime, "load_auth_environment", lambda: {
        "AZURE_TENANT_ID": tenant, "AUTH_AUDIENCES": client_id,
    })
    monkeypatch.setattr(iq_runtime, "build_async_credential", lambda **kwargs: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(iq_runtime, "principal_hash", AsyncMock(return_value="a" * 64))
    monkeypatch.setattr(iq_runtime, "CosmosStore", Store)
    monkeypatch.setattr(iq_runtime, "ManagedIQSafety", Safety)
    monkeypatch.setattr("accelerator_common.iq.m365_copilot_retrieval.httpx.AsyncClient", Graph)
    monkeypatch.setattr("accelerator_common.iq.work_iq.delegated_mcp", work_transport)
    caplog.set_level("WARNING")
    settings = Settings(
        _env_file=None, COSMOSDB_ENDPOINT="https://example.documents.azure.com",
        IQ_CITATIONS_CONTAINER="iq_citations", IQ_OBO_CLIENT_ID=client_id,
        IQ_LOCAL_PUBLIC_CLIENT_ENABLED=True, IQ_LOCAL_PUBLIC_CLIENT_APPROVAL_REF="approved",
        BACKEND_HOST="127.0.0.1", IQ_M365_RETRIEVAL_SCOPE_URL=folder,
        IQ_M365_RETRIEVAL_CONSENT_REF="approved", IQ_M365_RETRIEVAL_APPROVED_DOCUMENTS=bindings,
        IQ_LANGUAGE_ENDPOINT="https://language.example", IQ_CONTENT_SAFETY_ENDPOINT="https://safety.example",
        IQ_WORK_APPROVED_PATHS="/me/drive/items/doc1/content",
    )
    flags = load_feature_flags({
        "ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "local", "IQ_WORK_ENABLED": "true",
        "IQ_M365_RETRIEVAL_ENABLED": "true", "IQ_WORK_BOUNDARY_SIGNOFF": "true",
        "ALLOW_EXTERNAL_DATA_BOUNDARY": "true",
    })
    req = IQRequest(query="review", corpus="finagent.work_document", scope="session", filters={"m365_url": folder})
    iq_runtime.clear_native_public_clients()
    try:
        for run in ("first", "second"):
            result = await iq_runtime.execute_iq(
                settings=settings, flags=flags, provider=IQProvider.WORK_IQ, req=req, session_id="s", run_id=run,
                tenant=tenant, oid=user, assertion=assertion,
            )
            assert len(result.citations) == 2
        work_req = IQRequest(
            query="review", corpus="finagent.work_document", scope="session",
            filters={"work_path": "/me/drive/items/doc1/content"},
        )
        work_result = await iq_runtime.execute_iq(
            settings=settings, flags=flags, provider=IQProvider.WORK_IQ, req=work_req, session_id="s", run_id="work",
            tenant=tenant, oid=user, assertion=assertion,
        )
        assert len(work_result.citations) == 1
        assert sdk_calls == ["interactive", "silent", "silent", "refresh"]
        assert len(citations) == 5 and all(item["snippet_preview"] is None for item in citations)
        assert all(item["outcome"] == "allowed" for item in audits if item["outcome"] != "error")
        assert "synthetic excerpt" not in repr(audits + citations)
        assert "synthetic work excerpt" not in repr(audits + citations)
        assert "opaque-unit-msal-token" not in caplog.text
    finally:
        iq_runtime.clear_native_public_clients()
