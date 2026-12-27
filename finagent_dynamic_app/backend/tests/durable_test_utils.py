"""Atomic Cosmos double for unit tests; this is not live-service evidence."""

from __future__ import annotations

import asyncio
import copy

from accelerator_common.hitl.approvals import ApprovalActor
from accelerator_common.hitl.workflow import DurableApprovalWorkflow


class _Conflict(Exception):
    status_code = 409


class _PreconditionFailed(Exception):
    status_code = 412


class DurableStoreDouble:
    def __init__(self) -> None:
        self.items = {}
        self.version = 0
        self.lock = asyncio.Lock()
        self.fail_audit = False
        self.fail_execution_checkpoint = False
        self.fail_plan_pointer = False

    async def read(self, container, item_id, partition_key):
        async with self.lock:
            return copy.deepcopy(self.items.get((container, partition_key, item_id)))

    async def create(self, container, item):
        await asyncio.sleep(0)
        async with self.lock:
            if self.fail_audit and container == "hitl_approval_audit":
                raise RuntimeError("injected audit failure")
            if self.fail_plan_pointer and item.get("kind") == "plan_gate_pointer":
                raise RuntimeError("injected plan pointer failure")
            if (
                self.fail_execution_checkpoint
                and item.get("kind") == "checkpoint_chunk"
                and item.get("chain_id", "").startswith("step-execution:")
            ):
                raise RuntimeError("injected execution checkpoint failure")
            key = (container, item["workflow_run_id"], item["id"])
            if key in self.items:
                raise _Conflict()
            self.version += 1
            result = {**copy.deepcopy(item), "_etag": str(self.version)}
            self.items[key] = result
            return copy.deepcopy(result)

    async def replace_if_match(self, container, item, etag):
        await asyncio.sleep(0)
        async with self.lock:
            key = (container, item["workflow_run_id"], item["id"])
            if key not in self.items or self.items[key]["_etag"] != etag:
                raise _PreconditionFailed()
            self.version += 1
            result = {**copy.deepcopy(item), "_etag": str(self.version)}
            self.items[key] = result
            return copy.deepcopy(result)


class LeaseDouble:
    def __init__(self) -> None:
        self.unsafe = False

    async def begin(self, *_args, **_kwargs) -> None:
        self.unsafe = True

    async def advance(self, _phase) -> None:
        return None


def approval_service() -> DurableApprovalWorkflow:
    return DurableApprovalWorkflow(DurableStoreDouble())


def actor(oid: str = "owner") -> ApprovalActor:
    return ApprovalActor(
        oid=oid,
        tenant_id="test-tenant",
        identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
