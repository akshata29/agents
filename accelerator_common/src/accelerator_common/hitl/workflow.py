"""MAF request-info gate backed by durable checkpoints and create-only audit."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from agent_framework import AgentSession, Executor, WorkflowBuilder, WorkflowContext, handler, response_handler

from accelerator_common.observability.audit_link import TraceLink, current_trace_link
from accelerator_common.observability.otel import current_handle
from accelerator_common.observability.redaction import RedactionPolicy
from accelerator_common.persistence.checkpoint_store import (
    CheckpointConflict,
    CosmosCheckpointStorage,
    LocalFileCheckpointStorage,
)
from accelerator_common.persistence.containers import MAF_CHECKPOINTS

from .approvals import ApprovalActor, ApprovalKind, AuditApprovalRecord
from .audit_store import ApprovalReplayError, CosmosApprovalAuditStore
from .session_checkpoint import restore_native_session, save_native_session

logger = logging.getLogger(__name__)
_WORKFLOW_NAME = "finagent-approval-v1"
_REQUEST_ID = "decision"


def _trace_link() -> TraceLink:
    try:
        return current_trace_link("finagent")
    except Exception:
        return TraceLink(app="finagent")


def _approval_id(run_id: str, session_id: str, kind: ApprovalKind, target: str, payload_sha256: str) -> str:
    value = json.dumps([run_id, session_id, kind, target, payload_sha256], separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class _ApprovalExecutor(Executor):
    def __init__(
        self,
        audit: CosmosApprovalAuditStore,
        storage: CosmosCheckpointStorage,
        checkpoint_id: str | None = None,
        actor: ApprovalActor | None = None,
        after_audit: Callable[[], Awaitable[None]] | None = None,
        prepare_request: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        super().__init__(id="approval")
        self.audit = audit
        self.storage = storage
        if storage.agent_session is None:
            raise ValueError("Approval workflows require a native AgentSession")
        self.agent_session = storage.agent_session
        self.checkpoint_id = checkpoint_id
        self.actor = actor
        self.after_audit = after_audit
        self.prepare_request = prepare_request

    async def on_checkpoint_save(self) -> dict[str, Any]:
        return save_native_session(self.agent_session)

    async def on_checkpoint_restore(self, state: dict[str, Any]) -> None:
        self.agent_session = restore_native_session(state, self.agent_session)
        self.storage.agent_session = self.agent_session

    @handler
    async def request(self, request: dict, ctx: WorkflowContext[dict]) -> None:
        self.storage.ensure_healthy()
        if self.prepare_request is not None:
            request = await self.prepare_request()
        self.storage.ensure_healthy()
        if request.get("agent_session_id") != self.agent_session.session_id:
            logger.warning("hitl.approval.session_mismatch")
            raise ValueError("Approval belongs to a different AgentSession")
        await ctx.request_info(request, dict, request_id=_REQUEST_ID)

    @response_handler
    async def decide(self, request: dict, response: dict, ctx: WorkflowContext[dict]) -> None:
        self.storage.ensure_healthy()
        actor = self.actor
        if (
            actor is None
            or response["checkpoint_id"] != self.checkpoint_id
            or request.get("agent_session_id") != self.agent_session.session_id
        ):
            logger.warning("hitl.approval.session_mismatch")
            raise ValueError("Approval checkpoint does not match")
        try:
            telemetry = current_handle()
        except Exception:
            telemetry = None
        if telemetry is not None and telemetry.sensitive_data:
            raise RuntimeError("Approval requires sensitive telemetry to be disabled")
        record = AuditApprovalRecord(
            approval_id=request["approval_id"],
            agent_session_id=self.agent_session.session_id,
            checkpoint_id=self.checkpoint_id,
            workflow_name=_WORKFLOW_NAME,
            workflow_run_id=request["workflow_run_id"],
            kind=request["kind"],
            step_or_tool_name=request["target"],
            payload_sha256=request["payload_sha256"],
            decision="approved" if response["approved"] else "rejected",
            approver_oid=actor.oid,
            approver_upn=actor.upn,
            tenant_id=actor.tenant_id,
            identity_assurance=actor.identity_assurance,
            token_claims_sha256=actor.token_claims_sha256,
            channel="web",
            requested_at_utc=datetime.fromisoformat(request["requested_at_utc"]),
            decided_at_utc=datetime.now(timezone.utc),
            request_trace=TraceLink.model_validate(request["request_trace"]),
            decision_trace=_trace_link(),
            telemetry_policy_version=RedactionPolicy().policy_version,
        )
        await self.audit.write(record)
        self.storage.ensure_healthy()
        if self.after_audit is not None:
            await self.after_audit()
        await ctx.yield_output({"approval_id": record.approval_id, "decision": record.decision})


class DurableApprovalWorkflow:
    """Create, resume and audit one immutable plan or step approval gate."""

    def __init__(self, store: Any, *, checkpoint_backend: str = "cosmos", file_root: str = ".finagent-checkpoints") -> None:
        if checkpoint_backend not in {"cosmos", "file"}:
            raise ValueError("Unsupported checkpoint backend")
        self.store = store
        self.audit = CosmosApprovalAuditStore(store)
        self.checkpoint_backend = checkpoint_backend
        self.file_root = file_root

    def checkpoint_storage(self, run_id: str, chain_id: str, session_id: str) -> CosmosCheckpointStorage:
        if not session_id:
            raise ValueError("A native AgentSession identifier is required")
        session = AgentSession(session_id=session_id)
        if self.checkpoint_backend == "file":
            return LocalFileCheckpointStorage(
                self.store, run_id, chain_id=chain_id, agent_session=session, root=self.file_root
            )
        return CosmosCheckpointStorage(self.store, run_id, chain_id=chain_id, agent_session=session)

    @staticmethod
    def _binding(
        *, run_id: str, session_id: str, kind: ApprovalKind, target: str, payload_sha256: str
    ) -> dict[str, str]:
        if not run_id or not session_id or not target or len(payload_sha256) != 64:
            raise ValueError("Approval binding is incomplete")
        if any(char not in "0123456789abcdef" for char in payload_sha256):
            raise ValueError("Approval payload hash is invalid")
        return {
            "workflow_run_id": run_id,
            "agent_session_id": session_id,
            "kind": kind,
            "target": target,
            "payload_sha256": payload_sha256,
            "approval_id": _approval_id(run_id, session_id, kind, target, payload_sha256),
        }

    async def _storage(self, binding: dict[str, str]) -> CosmosCheckpointStorage:
        chain_id = binding["approval_id"]
        if binding["kind"] == "plan_approval":
            pointer = await self.store.read(
                MAF_CHECKPOINTS.name, f"plan-gate-{binding['approval_id']}", binding["workflow_run_id"]
            )
            if pointer is not None:
                expected_chain = f"plan-draft:{binding['workflow_run_id']}"
                if (
                    pointer.get("kind") != "plan_gate_pointer"
                    or pointer.get("schema_version") != "maf-1.28"
                    or pointer.get("workflow_run_id") != binding["workflow_run_id"]
                    or pointer.get("agent_session_id") != binding["agent_session_id"]
                    or pointer.get("approval_id") != binding["approval_id"]
                    or pointer.get("chain_id") != expected_chain
                ):
                    raise ValueError("Plan approval checkpoint binding does not match")
                chain_id = expected_chain
        return self.checkpoint_storage(binding["workflow_run_id"], chain_id, binding["agent_session_id"])

    def _workflow(
        self,
        storage: CosmosCheckpointStorage,
        checkpoint_id: str | None = None,
        actor: ApprovalActor | None = None,
        after_audit: Callable[[], Awaitable[None]] | None = None,
        prepare_request: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ):
        return WorkflowBuilder(
            start_executor=_ApprovalExecutor(
                self.audit, storage, checkpoint_id, actor, after_audit, prepare_request
            ),
            checkpoint_storage=storage,
            name=_WORKFLOW_NAME,
        ).build()

    async def _check_session(self, run_id: str, session_id: str, *, create: bool) -> None:
        item_id = "approval-session"
        item = await self.store.read(MAF_CHECKPOINTS.name, item_id, run_id)
        if item is None and create:
            body = {
                "id": item_id,
                "workflow_run_id": run_id,
                "agent_session_id": session_id,
                "kind": "approval_session_binding",
                "schema_version": "maf-1.28",
            }
            try:
                item = await self.store.create(MAF_CHECKPOINTS.name, body)
            except Exception as exc:
                if getattr(exc, "status_code", None) != 409:
                    raise
                item = await self.store.read(MAF_CHECKPOINTS.name, item_id, run_id)
        if item is not None and (
            item.get("kind") != "approval_session_binding"
            or item.get("schema_version") != "maf-1.28"
            or item.get("workflow_run_id") != run_id
            or item.get("agent_session_id") != session_id
        ):
            logger.warning("hitl.approval.session_mismatch")
            raise ValueError("Approval belongs to a different session")

    async def get_record(
        self, *, run_id: str, session_id: str, kind: ApprovalKind, target: str, payload_sha256: str
    ) -> AuditApprovalRecord | None:
        binding = self._binding(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        await self._check_session(run_id, session_id, create=False)
        record = await self.audit.read(run_id, binding["approval_id"])
        if record and (
            record.agent_session_id != session_id
            or record.workflow_run_id != run_id
            or record.kind != kind
            or record.step_or_tool_name != target
            or record.payload_sha256 != payload_sha256
        ):
            logger.warning("hitl.approval.session_mismatch")
            raise ValueError("Stored approval binding does not match")
        return record

    async def inspect_gate(
        self, *, run_id: str, session_id: str, kind: ApprovalKind, target: str, payload_sha256: str
    ) -> dict[str, Any]:
        """Report gate state without exposing the internal claim token."""
        binding = self._binding(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        await self._check_session(run_id, session_id, create=False)
        record = await self.get_record(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        storage = await self._storage(binding)
        head = await storage._head()
        if head is None or head["current_checkpoint_id"] is None:
            checkpoint_state = "missing"
        elif head.get("completed"):
            checkpoint_state = "consumed"
        elif head.get("claim_token"):
            checkpoint_state = "claimed"
        else:
            checkpoint_state = "awaiting_decision"
        return {
            "checkpoint_state": checkpoint_state,
            "checkpoint_id": record.checkpoint_id if record else (
                head["current_checkpoint_id"] if head else None
            ),
            "audit_decision": record.decision if record else None,
            "identity_assurance": record.identity_assurance if record else None,
            "decided_at_utc": record.decided_at_utc if record else None,
        }

    async def prepare(
        self,
        *,
        run_id: str,
        session_id: str,
        kind: ApprovalKind,
        target: str,
        payload_sha256: str,
        create_if_missing: bool = True,
    ) -> None:
        binding = self._binding(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        await self._check_session(run_id, session_id, create=create_if_missing)
        if await self.audit.read(run_id, binding["approval_id"]) is not None:
            raise ApprovalReplayError("Approval has already been recorded")
        storage = await self._storage(binding)
        checkpoint = await storage.get_resumable(workflow_name=_WORKFLOW_NAME)
        if checkpoint is None:
            if not create_if_missing:
                raise CheckpointConflict("Approval checkpoint is missing; review and recreate the plan")
            request = self._request(binding)
            result = await self._workflow(storage).run(request)
            storage.ensure_healthy()
            if len(result.get_request_info_events()) != 1:
                raise RuntimeError("Approval request did not pause")
            checkpoint = await storage.get_resumable(workflow_name=_WORKFLOW_NAME)
        if checkpoint is None or _REQUEST_ID not in checkpoint.pending_request_info_events:
            raise RuntimeError("Approval request checkpoint is incomplete")
        request = checkpoint.pending_request_info_events[_REQUEST_ID].data
        if not isinstance(request, dict) or any(request.get(key) != value for key, value in binding.items()):
            logger.warning("hitl.approval.session_mismatch")
            raise ValueError("Approval request binding does not match")

    @staticmethod
    def _request(binding: dict[str, str]) -> dict[str, Any]:
        return {
            **binding,
            "requested_at_utc": datetime.now(timezone.utc).isoformat(),
            "request_trace": _trace_link().model_dump(mode="json"),
        }

    async def prepare_initial_plan(
        self, *, run_id: str, session_id: str, produce: Callable[[], Awaitable[str]]
    ) -> None:
        """Run the planner inside the workflow and checkpoint its approval request."""
        await self._check_session(run_id, session_id, create=True)
        chain_id = f"plan-draft:{run_id}"
        storage = self.checkpoint_storage(run_id, chain_id, session_id)
        if await storage.get_latest(workflow_name=_WORKFLOW_NAME) is not None:
            raise ApprovalReplayError("Initial plan workflow already exists")
        binding: dict[str, str] | None = None

        async def prepare_request() -> dict[str, Any]:
            nonlocal binding
            digest = await produce()
            binding = self._binding(
                run_id=run_id,
                session_id=session_id,
                kind="plan_approval",
                target=run_id,
                payload_sha256=digest,
            )
            return self._request(binding)

        result = await self._workflow(storage, prepare_request=prepare_request).run({"start": True})
        storage.ensure_healthy()
        checkpoint = await storage.get_resumable(workflow_name=_WORKFLOW_NAME)
        if (
            binding is None
            or len(result.get_request_info_events()) != 1
            or checkpoint is None
            or _REQUEST_ID not in checkpoint.pending_request_info_events
        ):
            raise RuntimeError("Planner approval checkpoint is incomplete")
        request = checkpoint.pending_request_info_events[_REQUEST_ID].data
        if not isinstance(request, dict) or any(request.get(key) != value for key, value in binding.items()):
            raise ValueError("Planner approval request binding does not match")
        await self.store.create(
            MAF_CHECKPOINTS.name,
            {
                "id": f"plan-gate-{binding['approval_id']}",
                "workflow_run_id": run_id,
                "agent_session_id": session_id,
                "kind": "plan_gate_pointer",
                "schema_version": "maf-1.28",
                "approval_id": binding["approval_id"],
                "chain_id": chain_id,
            },
        )

    async def decide(
        self,
        *,
        run_id: str,
        session_id: str,
        kind: ApprovalKind,
        target: str,
        payload_sha256: str,
        approved: bool,
        actor: ApprovalActor,
        after_audit: Callable[[], Awaitable[None]] | None = None,
    ) -> AuditApprovalRecord:
        await self.prepare(
            run_id=run_id,
            session_id=session_id,
            kind=kind,
            target=target,
            payload_sha256=payload_sha256,
            create_if_missing=False,
        )
        binding = self._binding(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        storage = await self._storage(binding)
        checkpoint = await storage.get_resumable(workflow_name=_WORKFLOW_NAME)
        if checkpoint is None:
            raise RuntimeError("Approval checkpoint is unavailable")
        await storage.claim_resume(checkpoint.checkpoint_id)
        result = await self._workflow(storage, checkpoint.checkpoint_id, actor, after_audit).run(
            checkpoint_id=checkpoint.checkpoint_id,
            responses={
                _REQUEST_ID: {
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "approved": approved,
                }
            },
        )
        storage.ensure_healthy()
        outputs = result.get_outputs()
        if outputs != [{"approval_id": binding["approval_id"], "decision": "approved" if approved else "rejected"}]:
            raise RuntimeError("Approval was not durably recorded")
        await storage.finish_resume()
        record = await self.get_record(
            run_id=run_id, session_id=session_id, kind=kind, target=target, payload_sha256=payload_sha256
        )
        if record is None:
            raise RuntimeError("Approval audit record is unavailable")
        return record
