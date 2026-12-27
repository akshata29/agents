"""Create-only approval audit writes; there is deliberately no delete API."""

from __future__ import annotations

from typing import Any

from accelerator_common.persistence.containers import HITL_APPROVAL_AUDIT

from .approvals import AuditApprovalRecord


class ApprovalReplayError(ValueError):
    """An approval identifier has already been recorded."""


class CosmosApprovalAuditStore:
    def __init__(self, store: Any, *, container: str = HITL_APPROVAL_AUDIT.name) -> None:
        self.store = store
        self.container = container

    async def write(self, record: AuditApprovalRecord) -> None:
        item = {"id": record.approval_id, **record.model_dump(mode="json")}
        try:
            await self.store.create(self.container, item)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 409:
                raise ApprovalReplayError("Approval has already been recorded") from None
            raise

    async def read(self, workflow_run_id: str, approval_id: str) -> AuditApprovalRecord | None:
        item = await self.store.read(self.container, approval_id, workflow_run_id)
        if item is None:
            return None
        return AuditApprovalRecord.model_validate(
            {key: value for key, value in item.items() if key != "id" and not key.startswith("_")}
        )
