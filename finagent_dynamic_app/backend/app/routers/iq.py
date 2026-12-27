"""Authenticated public-financial research through the IQ gateway."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from accelerator_common.iq import (
    IQDenied,
    IQProvider,
    IQRequest,
    IQUnavailable,
)
from accelerator_common.iq.m365_copilot_retrieval import approved_documents_configured
from accelerator_common.settings.feature_flags import load_feature_flags

from ..auth import get_authenticated_user_details
from ..infra.settings import Settings, load_iq_flags_environment
from ..services.iq_runtime import citation_container_approved, execute_iq

router = APIRouter(prefix="/api/iq", tags=["iq"])

_QUESTIONS = {
    "risk_factors": "Find public SEC filing passages about material risk factors for",
    "business_overview": "Find public SEC filing passages describing the business of",
    "recent_news": "Find recent public business news about",
}


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["foundry_iq", "web_iq", "work_iq", "fabric_iq"]
    ticker: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9.\-]{0,9}$")
    topic: Literal["risk_factors", "business_overview", "recent_news"] | None = None
    work_path: str | None = Field(default=None, min_length=1, max_length=1024)
    work_url: str | None = Field(default=None, min_length=1, max_length=2048)
    work_mode: Literal["file", "retrieval_preview", "copilot_retrieval"] | None = None
    iq_question: str | None = Field(default=None, min_length=1, max_length=4000)

    @field_validator("ticker", mode="before")
    @classmethod
    def normalize_ticker(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def require_provider_fields(self) -> "ResearchRequest":
        if self.provider in {"foundry_iq", "web_iq"}:
            if (
                not self.ticker or not self.topic or self.work_path is not None or self.work_url is not None
                or self.work_mode is not None or self.iq_question is not None
            ):
                raise ValueError("A ticker and public topic are required")
            if self.provider == "foundry_iq" and self.topic == "recent_news":
                raise ValueError("The SEC corpus does not provide news")
            if self.provider == "web_iq" and self.topic != "recent_news":
                raise ValueError("Web grounding is limited to public news")
        elif self.provider == "work_iq":
            if not self.iq_question or self.ticker is not None or self.topic is not None:
                raise ValueError("An approved work source and question are required")
            if self.work_mode in {"retrieval_preview", "copilot_retrieval"}:
                if not self.work_url or self.work_path is not None:
                    raise ValueError("An approved canonical SharePoint URL is required")
            elif not self.work_path or self.work_url is not None:
                raise ValueError("An approved work path is required")
        elif (
            not self.iq_question or self.work_path is not None or self.work_url is not None
            or self.work_mode is not None or self.ticker is not None or self.topic is not None
        ):
            raise ValueError("A Fabric question is required")
        return self


def _caller(request: Request) -> dict:
    user = get_authenticated_user_details(request.headers)
    if user.get("identity_assurance") != "entra_jwt_validated" or not user.get("auth_token"):
        raise HTTPException(status_code=401, detail="A validated delegated user is required")
    return user


def _missing_common(settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.cosmosdb_endpoint:
        missing.append("Cosmos endpoint and IQ evidence containers")
    secret = settings.iq_principal_hmac_secret
    if not settings.iq_principal_hmac_secret_uri and (
        not secret or len(secret.get_secret_value().encode("utf-8")) < 32
    ):
        missing.append("approved principal HMAC secret (at least 32 bytes)")
    if not settings.iq_language_endpoint:
        missing.append("managed PII endpoint")
    if not settings.iq_content_safety_endpoint:
        missing.append("Prompt Shields endpoint")
    if not citation_container_approved(settings):
        missing.append("approved citation storage and scoped access")
    return missing


@router.get("/status")
async def iq_status(request: Request) -> dict:
    _caller(request)
    settings: Settings = request.app.state.settings
    flags = load_feature_flags(load_iq_flags_environment())
    common = _missing_common(settings)
    foundry_missing = list(common)
    for name, value in (
        ("Search endpoint", settings.iq_foundry_endpoint),
        ("public SEC knowledge base", settings.iq_foundry_knowledge_base),
        ("public SEC knowledge source", settings.iq_foundry_knowledge_source),
    ):
        if not value:
            foundry_missing.append(name)
    if flags.foundry_iq_require_user_acl:
        foundry_missing.append("public-corpus ACL decision; protected retrieval is not yet verified")
    web_missing = list(common)
    if not (flags.allow_external_data_boundary and flags.values["IQ_WEB_BOUNDARY_SIGNOFF"]):
        web_missing.append("customer web data-boundary approval")
    if not settings.apim_gateway_url:
        web_missing.append("APIM gateway")
    work_missing = list(common)
    if not settings.iq_obo_client_id:
        work_missing.append("delegated OBO application and federated identity")
    if not settings.iq_work_approved_paths:
        work_missing.append("data-owner-approved exact document paths")
    if not (flags.allow_external_data_boundary and flags.values["IQ_WORK_BOUNDARY_SIGNOFF"]):
        work_missing.append("customer Work IQ data-boundary approval")
    retrieval_missing = list(common)
    if not settings.iq_obo_client_id:
        retrieval_missing.append("delegated OBO application and federated identity")
    if not settings.iq_work_retrieval_scope_url:
        retrieval_missing.append("data-owner-approved SharePoint scope URL")
    if not (flags.allow_external_data_boundary and flags.values["IQ_WORK_BOUNDARY_SIGNOFF"]):
        retrieval_missing.append("customer Work IQ data-boundary approval")
    if not settings.iq_work_retrieval_preview_acceptance_id:
        retrieval_missing.append("named Work IQ retrieval preview acceptance")
    if not settings.iq_work_retrieval_exception_id:
        retrieval_missing.append("security-approved exception for the read/write WorkIQAgent.Ask scope")
    copilot_missing = list(common)
    if not settings.iq_obo_client_id:
        copilot_missing.append("delegated OBO application and federated identity")
    if not settings.iq_m365_retrieval_scope_url:
        copilot_missing.append("data-owner-approved SharePoint folder URL")
    if not settings.iq_m365_retrieval_consent_ref:
        copilot_missing.append("tenant consent to Files.Read.All and Sites.Read.All")
    if not approved_documents_configured(settings.iq_m365_retrieval_approved_documents):
        copilot_missing.append("data-owner-approved exact document IDs and names")
    if not (flags.allow_external_data_boundary and flags.values["IQ_WORK_BOUNDARY_SIGNOFF"]):
        copilot_missing.append("customer Microsoft 365 data-boundary approval")
    fabric_missing = list(common)
    if not settings.iq_obo_client_id:
        fabric_missing.append("delegated OBO application and federated identity")
    if not all((settings.iq_fabric_workspace_id, settings.iq_fabric_agent_id,
                settings.iq_fabric_tool_name, settings.iq_fabric_question_argument)):
        fabric_missing.append("data-owner-approved published Fabric data agent and tool")
    if not (flags.allow_external_data_boundary and flags.values["IQ_FABRIC_BOUNDARY_SIGNOFF"]):
        fabric_missing.append("customer Fabric data-boundary approval")

    def status(enabled: bool, missing: list[str]) -> dict:
        return {
            "state": "disabled" if not enabled else "blocked" if missing else "configured_not_verified",
            "missing": missing,
            "live_verified": False,
        }
    return {
        "foundry_iq": status(flags.iq_foundry_enabled, foundry_missing),
        "web_iq": status(flags.iq_web_enabled, web_missing),
        "work_iq": status(flags.iq_work_enabled, work_missing),
        "work_iq_retrieval": status(
            flags.iq_work_enabled and flags.values["FEATURE_WORK_IQ_PREVIEW"], retrieval_missing
        ),
        "m365_copilot_retrieval": status(
            flags.iq_work_enabled and flags.values["IQ_M365_RETRIEVAL_ENABLED"], copilot_missing
        ),
        "fabric_iq": status(flags.iq_fabric_enabled, fabric_missing),
    }


@router.get("/evaluation/status")
async def evaluation_status(request: Request) -> dict:
    _caller(request)
    try:
        sdk_version = version("azure-ai-evaluation")
    except PackageNotFoundError:
        sdk_version = None
    return {
        "sdk_installed": sdk_version is not None,
        "sdk_version": sdk_version,
        "selector": "implemented",
        "metadata_diagnostics": "local_only_non_gating",
        "golden_dataset": "blocked_pending_D12_interview_and_review",
        "model_quality": "not_evaluated",
        "acceptance": "not_run",
    }


def _public_view(result) -> dict:
    by_id = {citation.citation_id: citation for citation in result.citations}
    items = []
    for passage in result.passages:
        citation = by_id[passage.citation_id]
        items.append({
            "text": passage.text,
            "source": {
                "source_uri": citation.source_uri,
                "source_title": citation.source_title,
                "provider": citation.provider.value,
                "backend": citation.backend,
                "data_boundary": citation.data_boundary.value,
                "acl_mode": citation.acl_mode.value,
                "retrieved_at": citation.retrieved_at.isoformat(),
                "is_fallback": citation.is_fallback,
            },
        })
    return {
        "provider": result.provider.value,
        "backend": result.backend,
        "degraded": result.degraded,
        "items": items,
        "warnings": (
            result.warnings + ["Web search results may include provider-cached content; freshness is not guaranteed."]
            if result.provider == IQProvider.WEB_IQ else result.warnings
        ),
    }


@router.post("/research")
async def public_research(body: ResearchRequest, request: Request) -> dict:
    user = _caller(request)
    settings: Settings = request.app.state.settings
    flags = load_feature_flags(load_iq_flags_environment())
    tenant, oid = user.get("tenant_id"), user.get("user_principal_id")
    if not tenant or not oid:
        raise HTTPException(status_code=401, detail="A validated delegated user is required.")
    session_id, run_id = str(uuid4()), str(uuid4())
    provider = IQProvider(body.provider)
    if provider in {IQProvider.FOUNDRY_IQ, IQProvider.WEB_IQ}:
        req = IQRequest(
            query=f"{_QUESTIONS[body.topic or 'risk_factors']} {body.ticker}.",
            corpus="finagent.public_filings" if provider == IQProvider.FOUNDRY_IQ else "finagent.public_news",
            scope="public",
            filters={"ticker": body.ticker} if provider == IQProvider.FOUNDRY_IQ and body.ticker else {},
        )
    elif provider == IQProvider.WORK_IQ:
        req = IQRequest(
            query=body.iq_question or "", corpus="finagent.work_document",
            scope="session",
            filters=(
                {"m365_url": body.work_url or ""} if body.work_mode == "copilot_retrieval"
                else {"work_url": body.work_url or ""} if body.work_mode == "retrieval_preview"
                else {"work_path": body.work_path or ""}
            ),
        )
    else:
        req = IQRequest(query=body.iq_question or "", corpus="finagent.fabric_data_agent", scope="session")
    try:
        result = await execute_iq(
            settings=settings, flags=flags, provider=provider, req=req, session_id=session_id, run_id=run_id,
            tenant=str(tenant), oid=str(oid), assertion=user["auth_token"],
        )
        return _public_view(result)
    except IQDenied as exc:
        raise HTTPException(status_code=403, detail=f"IQ request denied: {exc.reason_code}.") from exc
    except IQUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"IQ service unavailable: {exc.reason_code}.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="IQ service configuration is invalid.") from exc
