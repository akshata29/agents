"""Provider-neutral IQ requests, citations and fail-closed outcomes."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


class IQProvider(StrEnum):
    FOUNDRY_IQ = "foundry_iq"
    WEB_IQ = "web_iq"
    WORK_IQ = "work_iq"
    FABRIC_IQ = "fabric_iq"


class RunMode(StrEnum):
    INTERACTIVE = "interactive"
    UNATTENDED = "unattended"


class DataBoundary(StrEnum):
    LOCAL_ONLY = "local_only"
    AZURE_REGION_VNET = "azure_region_vnet"
    AZURE_NETWORK_UNVERIFIED = "azure_network_unverified"
    M365_BOUNDARY = "m365_boundary"
    FABRIC_BOUNDARY_MAY_EXIT = "fabric_boundary_may_exit"
    THIRD_PARTY_EXTERNAL = "third_party_external"
    PUBLIC_WEB_EXTERNAL = "public_web_external"

    @property
    def rank(self) -> int:
        return {
            DataBoundary.LOCAL_ONLY: 0,
            DataBoundary.AZURE_REGION_VNET: 1,
            DataBoundary.AZURE_NETWORK_UNVERIFIED: 1,
            DataBoundary.M365_BOUNDARY: 2,
            DataBoundary.FABRIC_BOUNDARY_MAY_EXIT: 2,
            DataBoundary.THIRD_PARTY_EXTERNAL: 3,
            DataBoundary.PUBLIC_WEB_EXTERNAL: 3,
        }[self]


class AclMode(StrEnum):
    USER_ENFORCED = "user_enforced"
    SERVICE_PUBLIC_CORPUS = "service_public_corpus"
    NONE_PUBLIC_WEB = "none_public_web"
    LOCAL_FILE = "local_file"


class IQDenied(RuntimeError):
    """A policy guard denied access; callers must not try a weaker provider."""

    def __init__(self, outcome: str, reason_code: str):
        self.outcome = outcome
        self.reason_code = reason_code
        super().__init__(reason_code)


class IQUnavailable(RuntimeError):
    """A required service, audit sink, or safety control is unavailable."""

    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


class IQCallContext(BaseModel):
    """Server-created context; user assertions are never included in dumps or reprs."""

    accelerator: Literal["finagent", "deep_research", "advisor"]
    session_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    run_mode: RunMode
    tenant_id: str
    principal_oid: str | None = None
    principal_hash: str | None = None
    user_assertion: SecretStr | None = Field(default=None, exclude=True, repr=False)
    allow_external_boundary: bool = False
    max_boundary: DataBoundary


class IQRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000)
    corpus: str = Field(min_length=1, max_length=128)
    top_k: int = Field(default=5, ge=1, le=5)
    effort: Literal["minimal", "low", "medium"] = "minimal"
    scope: Literal["session", "persistent", "tenant", "public"] = "session"
    filters: dict[str, str] = Field(default_factory=dict)

    @field_validator("query")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A query is required")
        return value


class CitationRecord(BaseModel):
    """Stored citation. Source text is never persisted as a raw payload."""

    schema_version: Literal["iq.citation.v1"] = "iq.citation.v1"
    citation_id: str
    retrieval_id: str
    accelerator: str
    session_id: str
    run_id: str
    provider: IQProvider
    backend: str
    is_fallback: bool
    source_uri: str
    source_title: str | None = None
    document_id: str | None = None
    chunk_id: str | None = None
    locator: str | None = None
    snippet_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    snippet_preview: str | None = Field(default=None, max_length=240)
    relevance_score: float | None = None
    retrieved_at: datetime
    acl_mode: AclMode
    acl_enforced: bool
    data_boundary: DataBoundary
    sensitivity: Literal["public", "internal", "confidential", "restricted"]
    principal_hash: str | None = None
    redaction_applied: bool
    redaction_policy_version: str | None = None
    kb_or_index: str | None = None
    api_version: str | None = None
    retention_class: Literal["session", "standard", "records_hold"] = "session"
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def enforce_security_invariants(self) -> "CitationRecord":
        if self.acl_enforced and (self.acl_mode != AclMode.USER_ENFORCED or not self.principal_hash):
            raise ValueError("An enforced user ACL requires a principal hash")
        if self.sensitivity == "restricted" and self.snippet_preview is not None:
            raise ValueError("Restricted citations cannot include previews")
        parsed = urlsplit(self.source_uri)
        if parsed.username or parsed.password:
            raise ValueError("Source URI cannot contain credentials")
        if any(
            key.lower() in {"sig", "sv"} or "token" in key.lower() or "key" in key.lower()
            for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        ):
            raise ValueError("Source URI cannot contain credential parameters")
        return self


class IQPassage(BaseModel):
    text: str
    citation_id: str


class IQResult(BaseModel):
    passages: list[IQPassage]
    citations: list[CitationRecord]
    provider: IQProvider
    backend: str
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)


class SourcePassage(BaseModel):
    """Transient result from a provider; the gateway owns citation metadata."""

    text: str = Field(min_length=1, max_length=40000)
    source_uri: str = Field(min_length=1, max_length=4096)
    source_title: str | None = Field(default=None, max_length=500)
    document_id: str | None = None
    chunk_id: str | None = None
    locator: str | None = None
    relevance_score: float | None = None


class IQRetriever(Protocol):
    provider: IQProvider
    backend: str
    boundary: DataBoundary
    acl_mode: AclMode
    kb_or_index: str | None
    api_version: str | None

    async def retrieve(self, req: IQRequest, ctx: IQCallContext) -> list[SourcePassage]: ...


class IQSafety(Protocol):
    async def redact(self, text: str) -> str: ...

    async def screen(self, query: str, passages: list[str]) -> None: ...


class IQEvidenceStore(Protocol):
    async def write_audit(self, record: dict) -> None: ...

    async def write_citations(self, citations: list[CitationRecord]) -> None: ...
