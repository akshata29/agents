"""Construct and close the real IQ gateway for one authenticated request."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from accelerator_common.foundry.client_factory import build_apim_openai_client
from accelerator_common.identity.credentials import build_async_credential
from accelerator_common.identity.easy_auth import EasyAuthConfig
from accelerator_common.iq import (
    DataBoundary, IQCallContext, IQGateway, IQProvider, IQRequest, IQResult, IQUnavailable, RunMode,
)
from accelerator_common.iq.delegation import DelegatedTokenBroker
from accelerator_common.iq.fabric_iq import FabricIQAdapter
from accelerator_common.iq.foundry_iq import FoundryIQAdapter
from accelerator_common.iq.m365_copilot_retrieval import M365CopilotRetrievalAdapter
from accelerator_common.iq.native_cache import NativePublicClientCache
from accelerator_common.iq.safety import ManagedIQSafety
from accelerator_common.iq.web_iq import WebIQAdapter
from accelerator_common.iq.work_iq import WorkIQAdapter
from accelerator_common.iq.work_iq_retrieval import WorkIQRetrievalAdapter
from accelerator_common.persistence.cosmos_store import CosmosStore
from accelerator_common.settings.feature_flags import FeatureFlags

from ..infra.settings import Settings, load_auth_environment
from .iq_evidence import CosmosIQEvidence
from .local_iq_guard import local_public_client_allowed

_NATIVE_PUBLIC_CLIENTS = NativePublicClientCache()


def clear_native_public_clients() -> None:
    """Discard process-local delegated sessions during backend shutdown."""
    _NATIVE_PUBLIC_CLIENTS.clear()


def citation_container_approved(settings: Settings) -> bool:
    if settings.iq_citations_container == "iq_citations":
        return True
    return bool(
        settings.iq_citations_container == "iq_retrieval_audit"
        and settings.iq_citation_colocation_approval
        and settings.iq_citation_colocation_approval.strip()
    )


async def _key_vault_secret(uri: str, credential: Any) -> str:
    parsed = urlsplit(uri)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.lower().endswith(".vault.azure.net")
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.port not in (None, 443)
        or not re.fullmatch(r"/secrets/[A-Za-z0-9-]+(?:/[A-Za-z0-9]+)?/?", parsed.path)
    ):
        raise IQUnavailable("audit_key_reference_invalid")
    try:
        token = await credential.get_token("https://vault.azure.net/.default")
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.get(
                f"{uri.rstrip('/')}?api-version=7.4",
                headers={"Authorization": f"Bearer {token.token}"},
            )
            response.raise_for_status()
            payload = response.json()
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(value, str) or len(value.encode("utf-8")) < 32:
            raise ValueError("Invalid audit key")
        return value
    except Exception as exc:
        raise IQUnavailable("audit_key_unavailable") from exc


async def principal_hash(settings: Settings, tenant: str, oid: str, credential: Any) -> str:
    if settings.iq_principal_hmac_secret_uri:
        value = await _key_vault_secret(settings.iq_principal_hmac_secret_uri, credential)
    else:
        secret = settings.iq_principal_hmac_secret
        if not secret or len(secret.get_secret_value().encode("utf-8")) < 32:
            raise IQUnavailable("audit_identity_not_configured")
        value = secret.get_secret_value()
    return hmac.new(
        value.encode("utf-8"),
        f"{tenant}\0{oid}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _broker(
    settings: Settings, *, flags: FeatureFlags, allow_work_retrieval: bool = False, allow_m365_retrieval: bool = False
) -> DelegatedTokenBroker:
    if not settings.iq_obo_client_id:
        raise IQUnavailable("delegated_exchange_not_configured")
    auth = EasyAuthConfig.from_env(load_auth_environment())
    allowed = {
        settings.iq_obo_client_id.lower(),
        f"api://{settings.iq_obo_client_id}".lower(),
    }
    inbound_audiences = tuple(value for value in auth.audiences if value.lower() in allowed)
    if not inbound_audiences:
        raise IQUnavailable("delegated_exchange_audience_mismatch")
    local_public_client = local_public_client_allowed(settings, flags)
    return DelegatedTokenBroker(
        tenant_id=auth.tenant_id,
        client_id=settings.iq_obo_client_id,
        inbound_audiences=inbound_audiences,
        inbound_allowed_app_ids=auth.allowed_app_ids,
        managed_identity_client_id=settings.iq_obo_managed_identity_client_id or settings.azure_client_id,
        allow_work_retrieval=allow_work_retrieval,
        allow_m365_retrieval=allow_m365_retrieval,
        local_public_client=local_public_client,
        native_public_client_cache=_NATIVE_PUBLIC_CLIENTS if local_public_client else None,
    )


class _UnavailableSafety:
    async def redact(self, text: str) -> str:
        raise IQUnavailable("safety_service_not_configured")

    async def screen(self, query: str, passages: list[str]) -> None:
        raise IQUnavailable("safety_service_not_configured")


async def execute_iq(
    *,
    settings: Settings,
    flags: FeatureFlags,
    provider: IQProvider,
    req: IQRequest,
    session_id: str,
    run_id: str,
    tenant: str,
    oid: str,
    assertion: str,
) -> IQResult:
    """Run one user-bound retrieval; credentials and source content stay request-local."""
    if not settings.cosmosdb_endpoint or not citation_container_approved(settings):
        raise IQUnavailable("audit_storage_not_configured")
    boundaries = {
        IQProvider.FOUNDRY_IQ: DataBoundary.AZURE_NETWORK_UNVERIFIED,
        IQProvider.WEB_IQ: DataBoundary.PUBLIC_WEB_EXTERNAL,
        IQProvider.WORK_IQ: DataBoundary.M365_BOUNDARY,
        IQProvider.FABRIC_IQ: DataBoundary.FABRIC_BOUNDARY_MAY_EXIT,
    }
    credential = build_async_credential(client_id=settings.azure_client_id)
    web_client: Any = None
    try:
        ctx = IQCallContext(
            accelerator="finagent",
            session_id=session_id,
            run_id=run_id,
            run_mode=RunMode.INTERACTIVE,
            tenant_id=tenant,
            principal_oid=oid,
            principal_hash=await principal_hash(settings, tenant, oid, credential),
            user_assertion=SecretStr(assertion),
            allow_external_boundary=flags.allow_external_data_boundary,
            max_boundary=boundaries[provider],
        )
        async with CosmosStore(settings.cosmosdb_endpoint, settings.cosmosdb_database, credential) as store:
            evidence = CosmosIQEvidence(store, citations_container=settings.iq_citations_container or "")
            providers = {}
            if (
                provider == IQProvider.FOUNDRY_IQ
                and flags.iq_foundry_enabled
                and settings.iq_foundry_endpoint
                and settings.iq_foundry_knowledge_base
                and settings.iq_foundry_knowledge_source
            ):
                providers[provider] = FoundryIQAdapter(
                    endpoint=settings.iq_foundry_endpoint,
                    knowledge_base=settings.iq_foundry_knowledge_base,
                    knowledge_source=settings.iq_foundry_knowledge_source,
                    credential=credential,
                    require_user_acl=flags.foundry_iq_require_user_acl,
                    content_field=settings.iq_foundry_content_field,
                )
            elif provider == IQProvider.WEB_IQ and flags.iq_web_enabled and settings.apim_gateway_url:
                maf_client = build_apim_openai_client(
                    gateway_url=settings.apim_gateway_url,
                    credential=credential,
                    scope=settings.resolved_apim_audience_scope(),
                    model=settings.model_specialist,
                    role="specialist",
                    tenant_id=settings.azure_tenant_id,
                )
                web_client = maf_client.client
                providers[provider] = WebIQAdapter(client=web_client, model=settings.model_specialist)
            elif provider == IQProvider.WORK_IQ and flags.iq_work_enabled:
                if "m365_url" in req.filters and settings.iq_m365_retrieval_scope_url:
                    providers[provider] = M365CopilotRetrievalAdapter(
                        token_broker=_broker(
                            settings, flags=flags,
                            allow_m365_retrieval=bool(
                                flags.values["IQ_M365_RETRIEVAL_ENABLED"] and settings.iq_m365_retrieval_consent_ref
                            ),
                        ),
                        approved_scope_url=settings.iq_m365_retrieval_scope_url,
                        enabled=flags.values["IQ_M365_RETRIEVAL_ENABLED"],
                        consent_reference=settings.iq_m365_retrieval_consent_ref,
                        approved_documents=settings.iq_m365_retrieval_approved_documents,
                    )
                elif "work_url" in req.filters and settings.iq_work_retrieval_scope_url:
                    providers[provider] = WorkIQRetrievalAdapter(
                        token_broker=_broker(
                            settings, flags=flags,
                            allow_work_retrieval=bool(
                                flags.values["FEATURE_WORK_IQ_PREVIEW"]
                                and settings.iq_work_retrieval_preview_acceptance_id
                                and settings.iq_work_retrieval_exception_id
                            ),
                        ),
                        approved_scope_url=settings.iq_work_retrieval_scope_url,
                        preview_enabled=flags.values["FEATURE_WORK_IQ_PREVIEW"],
                        preview_acceptance_id=settings.iq_work_retrieval_preview_acceptance_id,
                        privilege_exception_id=settings.iq_work_retrieval_exception_id,
                    )
                elif settings.iq_work_approved_paths:
                    paths = tuple(path.strip() for path in settings.iq_work_approved_paths.split(",") if path.strip())
                    providers[provider] = WorkIQAdapter(token_broker=_broker(settings, flags=flags), approved_paths=paths)
            elif (
                provider == IQProvider.FABRIC_IQ
                and flags.iq_fabric_enabled
                and settings.iq_fabric_workspace_id
                and settings.iq_fabric_agent_id
                and settings.iq_fabric_approved_workspace_id
                and settings.iq_fabric_approved_model_id
                and settings.iq_fabric_tool_name
                and settings.iq_fabric_question_argument
            ):
                providers[provider] = FabricIQAdapter(
                    token_broker=_broker(settings, flags=flags),
                    workspace_id=settings.iq_fabric_workspace_id,
                    agent_id=settings.iq_fabric_agent_id,
                    approved_workspace_id=settings.iq_fabric_approved_workspace_id,
                    approved_model_id=settings.iq_fabric_approved_model_id,
                    tool_name=settings.iq_fabric_tool_name,
                    question_argument=settings.iq_fabric_question_argument,
                )
            safety = (
                ManagedIQSafety(
                    language_endpoint=settings.iq_language_endpoint,
                    safety_endpoint=settings.iq_content_safety_endpoint,
                    credential=credential,
                )
                if settings.iq_language_endpoint and settings.iq_content_safety_endpoint
                else _UnavailableSafety()
            )
            return await IQGateway(flags=flags, providers=providers, safety=safety, evidence=evidence).retrieve(
                provider, req, ctx
            )
    finally:
        if web_client is not None:
            await web_client.close()
        await credential.close()
