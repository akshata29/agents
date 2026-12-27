"""Content-free approval and immutable audit contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from accelerator_common.observability.audit_link import TraceLink

ApprovalKind = Literal["plan_approval", "step_approval", "tool_approval", "recommendation_release"]
IdentityAssurance = Literal["backend_validated_jwt", "host_attested", "unverified_dev"]
Decision = Literal["approved", "rejected", "modified", "timeout", "abandoned"]
_HASH = r"^[0-9a-f]{64}$"


class ApprovalActor(BaseModel):
    """Verified identity only; no token or request headers are retained."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    oid: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    upn: str | None = None
    identity_assurance: IdentityAssurance
    token_claims_sha256: str | None = Field(default=None, pattern=_HASH)

    @model_validator(mode="after")
    def validate_assurance(self) -> "ApprovalActor":
        if self.identity_assurance == "backend_validated_jwt" and self.token_claims_sha256 is None:
            raise ValueError("A backend-validated approval requires a verified claims hash")
        if self.identity_assurance != "backend_validated_jwt" and self.token_claims_sha256 is not None:
            raise ValueError("A claims hash requires backend validation")
        return self


class AuditApprovalRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_id: str
    agent_session_id: str
    checkpoint_id: str
    workflow_name: str
    workflow_run_id: str
    kind: ApprovalKind
    step_or_tool_name: str
    payload_sha256: str = Field(pattern=_HASH)
    decision: Decision
    approver_oid: str
    approver_upn: str | None = None
    tenant_id: str
    identity_assurance: IdentityAssurance
    token_claims_sha256: str | None = Field(default=None, pattern=_HASH)
    channel: Literal["web", "teams", "copilot", "hosted"]
    card_activity_id: str | None = None
    requested_at_utc: datetime
    decided_at_utc: datetime | None
    request_trace: TraceLink
    decision_trace: TraceLink | None
    telemetry_policy_version: str
    sensitive_data_mode: Literal["off"] = "off"

    @model_validator(mode="after")
    def validate_assurance(self) -> "AuditApprovalRecord":
        ApprovalActor(
            oid=self.approver_oid,
            tenant_id=self.tenant_id,
            upn=self.approver_upn,
            identity_assurance=self.identity_assurance,
            token_claims_sha256=self.token_claims_sha256,
        )
        return self
