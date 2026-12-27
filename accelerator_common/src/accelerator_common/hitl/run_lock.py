"""Fail-closed, cross-process workflow mutation lock."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from accelerator_common.persistence.containers import MAF_CHECKPOINTS


class WorkflowBusyError(RuntimeError):
    """A workflow is already being changed or requires recovery."""


class WorkflowLease:
    """A non-expiring lease: an interrupted unsafe mutation requires investigation."""

    def __init__(self, store: Any, workflow_run_id: str) -> None:
        self.store = store
        self.workflow_run_id = workflow_run_id
        self.item_id = "lock-" + hashlib.sha256(workflow_run_id.encode("utf-8")).hexdigest()
        self.token = uuid.uuid4().hex
        self.item: dict[str, Any] | None = None
        self.unsafe = False

    @classmethod
    async def inspect(cls, store: Any, workflow_run_id: str) -> dict[str, Any]:
        """Return safe lock metadata without disclosing its ownership token."""
        lease = cls(store, workflow_run_id)
        item = await store.read(MAF_CHECKPOINTS.name, lease.item_id, workflow_run_id)
        if item is None:
            return {"locked": False}
        lease._validate(item)
        if not item.get("owner"):
            return {"locked": False}
        return {
            "locked": True,
            "session_id": item.get("agent_session_id"),
            "operation": item.get("operation") or "unknown",
            "phase": item.get("phase") or "unknown",
            "target_id": item.get("target_id"),
            "payload_sha256": item.get("payload_sha256"),
            "started_at_utc": item.get("started_at_utc"),
            "updated_at_utc": item.get("updated_at_utc"),
        }

    def _validate(self, item: dict[str, Any]) -> None:
        if (
            item.get("kind") != "workflow_lock"
            or item.get("schema_version") != "maf-1.28"
            or item.get("workflow_run_id") != self.workflow_run_id
            or not item.get("_etag")
        ):
            raise WorkflowBusyError("Workflow lock is invalid")

    async def __aenter__(self) -> "WorkflowLease":
        container = MAF_CHECKPOINTS.name
        current = await self.store.read(container, self.item_id, self.workflow_run_id)
        if current is None:
            body = {
                "id": self.item_id,
                "workflow_run_id": self.workflow_run_id,
                "kind": "workflow_lock",
                "schema_version": "maf-1.28",
                "owner": self.token,
            }
            try:
                self.item = await self.store.create(container, body)
                return self
            except Exception as exc:
                if getattr(exc, "status_code", None) == 409:
                    raise WorkflowBusyError("Workflow is already changing") from None
                raise
        self._validate(current)
        if current.get("owner"):
            raise WorkflowBusyError("Workflow is already changing or needs recovery")
        body = {key: value for key, value in current.items() if not key.startswith("_")}
        body["owner"] = self.token
        try:
            self.item = await self.store.replace_if_match(container, body, current["_etag"])
        except Exception as exc:
            if getattr(exc, "status_code", None) in (409, 412):
                raise WorkflowBusyError("Workflow is already changing") from None
            raise
        return self

    async def begin(
        self,
        operation: str,
        *,
        session_id: str,
        target_id: str | None = None,
        payload_sha256: str | None = None,
    ) -> None:
        """Persist the operation before any uncertain mutation can occur."""
        self.unsafe = True
        now = datetime.now(timezone.utc).isoformat()
        await self._replace(
            operation=operation,
            phase="started",
            agent_session_id=session_id,
            target_id=target_id,
            payload_sha256=payload_sha256,
            started_at_utc=now,
            updated_at_utc=now,
        )

    async def advance(self, phase: str) -> None:
        if not self.unsafe:
            raise WorkflowBusyError("Workflow operation was not started")
        await self._replace(phase=phase, updated_at_utc=datetime.now(timezone.utc).isoformat())

    async def _replace(self, **changes: Any) -> None:
        if self.item is None or self.item.get("owner") != self.token:
            raise WorkflowBusyError("Workflow lock is no longer owned")
        self._validate(self.item)
        body = {key: value for key, value in self.item.items() if not key.startswith("_")}
        body.update(changes)
        try:
            self.item = await self.store.replace_if_match(MAF_CHECKPOINTS.name, body, self.item["_etag"])
        except Exception as exc:
            if getattr(exc, "status_code", None) in (409, 412):
                raise WorkflowBusyError("Workflow lock changed concurrently") from None
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.unsafe or self.item is None:
            return
        await self._replace(
            owner=None,
            operation=None,
            phase=None,
            agent_session_id=None,
            target_id=None,
            payload_sha256=None,
            started_at_utc=None,
            updated_at_utc=None,
        )
