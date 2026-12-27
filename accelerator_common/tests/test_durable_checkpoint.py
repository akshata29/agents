"""Checkpoint tests use an atomic in-memory Cosmos double, not a live service."""

from __future__ import annotations

import asyncio
import copy
import multiprocessing
import shutil
import uuid
from pathlib import Path

import pytest
from agent_framework import AgentSession, Executor, WorkflowBuilder, WorkflowCheckpoint, WorkflowContext, handler, response_handler

from accelerator_common.persistence.checkpoint_store import (
    CheckpointConflict,
    CheckpointIntegrityError,
    CosmosCheckpointStorage,
    LocalFileCheckpointStorage,
    checkpoint_backend_from_environment,
)
from accelerator_common.hitl.approvals import ApprovalActor
from accelerator_common.hitl.audit_store import ApprovalReplayError
from accelerator_common.hitl.run_lock import WorkflowBusyError, WorkflowLease
from accelerator_common.hitl.workflow import DurableApprovalWorkflow


class _Conflict(Exception):
    status_code = 409


class _PreconditionFailed(Exception):
    status_code = 412


class _CosmosDouble:
    def __init__(self) -> None:
        self.items = {}
        self.version = 0
        self.lock = asyncio.Lock()
        self.fail_chunk_index = None
        self.fail_audit = False

    async def read(self, container, item_id, partition_key):
        async with self.lock:
            return copy.deepcopy(self.items.get((container, partition_key, item_id)))

    async def create(self, container, item):
        await asyncio.sleep(0)
        async with self.lock:
            if container == "hitl_approval_audit" and self.fail_audit:
                raise RuntimeError("injected audit failure")
            if item.get("kind") == "checkpoint_chunk" and item["index"] == self.fail_chunk_index:
                raise RuntimeError("injected partial write")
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


class _ProcessCosmosDouble:
    def __init__(self, items, version, lock):
        self.items, self.version, self.lock = items, version, lock

    async def read(self, container, item_id, partition_key):
        with self.lock:
            return copy.deepcopy(self.items.get((container, partition_key, item_id)))

    async def create(self, container, item):
        with self.lock:
            key = (container, item["workflow_run_id"], item["id"])
            if key in self.items:
                raise _Conflict()
            self.version.value += 1
            result = {**copy.deepcopy(item), "_etag": str(self.version.value)}
            self.items[key] = result
            return result

    async def replace_if_match(self, container, item, etag):
        with self.lock:
            key = (container, item["workflow_run_id"], item["id"])
            current = self.items.get(key)
            if current is None or current["_etag"] != etag:
                raise _PreconditionFailed()
            self.version.value += 1
            result = {**copy.deepcopy(item), "_etag": str(self.version.value)}
            self.items[key] = result
            return result


def _claim_in_process(items, version, lock, start, results, checkpoint_id):
    async def claim():
        storage = CosmosCheckpointStorage(_ProcessCosmosDouble(items, version, lock), "run", chain_id="gate")
        try:
            await storage.claim_resume(checkpoint_id)
            return "winner"
        except CheckpointConflict:
            return "conflict"

    start.wait(20)
    results.put(asyncio.run(claim()))


def _claim_file_in_process(items, version, lock, start, results, checkpoint_id, root):
    async def claim():
        storage = LocalFileCheckpointStorage(
            _ProcessCosmosDouble(items, version, lock), "run", chain_id="gate",
            agent_session=AgentSession(session_id="session"), root=root,
        )
        try:
            await storage.claim_resume(checkpoint_id)
            return "winner"
        except CheckpointConflict:
            return "conflict"

    start.wait(20)
    results.put(asyncio.run(claim()))


def test_two_os_processes_have_exactly_one_resume_winner():
    context = multiprocessing.get_context("spawn")
    with context.Manager() as manager:
        items, version, lock = manager.dict(), manager.Value("i", 0), manager.Lock()
        start, results = manager.Event(), manager.Queue()
        store = _ProcessCosmosDouble(items, version, lock)
        checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
        asyncio.run(CosmosCheckpointStorage(store, "run", chain_id="gate").save(checkpoint))
        processes = [
            context.Process(
                target=_claim_in_process,
                args=(items, version, lock, start, results, checkpoint.checkpoint_id),
            )
            for _ in range(2)
        ]
        try:
            for process in processes:
                process.start()
            start.set()
            for process in processes:
                process.join(20)
            assert all(process.exitcode == 0 for process in processes)
            assert sorted([results.get(timeout=5), results.get(timeout=5)]) == ["conflict", "winner"]
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()


def test_native_file_checkpoint_claim_is_single_winner_across_processes():
    root = Path(".p03-final-source") / f"multi-file-{uuid.uuid4().hex}"
    context = multiprocessing.get_context("spawn")
    try:
        with context.Manager() as manager:
            items, version, lock = manager.dict(), manager.Value("i", 0), manager.Lock()
            start, results = manager.Event(), manager.Queue()
            storage = LocalFileCheckpointStorage(
                _ProcessCosmosDouble(items, version, lock), "run", chain_id="gate",
                agent_session=AgentSession(session_id="session"), root=root,
            )
            checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
            asyncio.run(storage.save(checkpoint))
            processes = [
                context.Process(
                    target=_claim_file_in_process,
                    args=(items, version, lock, start, results, checkpoint.checkpoint_id, str(root)),
                )
                for _ in range(2)
            ]
            try:
                for process in processes:
                    process.start()
                start.set()
                for process in processes:
                    process.join(20)
                assert all(process.exitcode == 0 for process in processes)
                assert sorted([results.get(timeout=5), results.get(timeout=5)]) == ["conflict", "winner"]
            finally:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join()
    finally:
        shutil.rmtree(root, ignore_errors=True)


class _Gate(Executor):
    @handler
    async def ask(self, message: dict, ctx: WorkflowContext[dict]) -> None:
        await ctx.request_info(message, dict, request_id="decision")

    @response_handler
    async def decide(self, request: dict, response: dict, ctx: WorkflowContext[dict]) -> None:
        await ctx.yield_output({"request": request, "response": response})


def _workflow(storage):
    return WorkflowBuilder(start_executor=_Gate(id="gate"), checkpoint_storage=storage, name="test-gate").build()


@pytest.mark.asyncio
async def test_real_maf_gate_restarts_and_only_one_process_can_resume():
    database = _CosmosDouble()
    initial = CosmosCheckpointStorage(database, "run", chain_id="gate")
    events = await _workflow(initial).run({"session": "session", "hash": "a" * 64})
    initial.ensure_healthy()
    assert len(events.get_request_info_events()) == 1
    checkpoint = await initial.get_latest(workflow_name="test-gate")
    assert checkpoint is not None and "decision" in checkpoint.pending_request_info_events

    first = CosmosCheckpointStorage(database, "run", chain_id="gate")
    second = CosmosCheckpointStorage(database, "run", chain_id="gate")
    claims = await asyncio.gather(
        first.claim_resume(checkpoint.checkpoint_id),
        second.claim_resume(checkpoint.checkpoint_id),
        return_exceptions=True,
    )
    assert sum(result is None for result in claims) == 1
    assert sum(isinstance(result, CheckpointConflict) for result in claims) == 1
    winner = first if claims[0] is None else second
    loser = second if winner is first else first
    with pytest.raises(CheckpointConflict):
        await loser.load(checkpoint.checkpoint_id)

    resumed = await _workflow(winner).run(
        checkpoint_id=checkpoint.checkpoint_id, responses={"decision": {"approved": True}}
    )
    winner.ensure_healthy()
    assert resumed.get_outputs() == [
        {"request": {"session": "session", "hash": "a" * 64}, "response": {"approved": True}}
    ]
    await winner.finish_resume()
    inspector = CosmosCheckpointStorage(database, "run", chain_id="gate")
    assert await inspector.get_latest(workflow_name="test-gate") is not None
    assert len(await inspector.list_checkpoints(workflow_name="test-gate")) >= 2
    with pytest.raises(CheckpointConflict):
        await inspector.get_resumable(workflow_name="test-gate")
    with pytest.raises(CheckpointConflict):
        await CosmosCheckpointStorage(database, "run", chain_id="gate").claim_resume(checkpoint.checkpoint_id)


@pytest.mark.asyncio
async def test_concurrent_children_have_one_published_winner():
    database = _CosmosDouble()
    first = CosmosCheckpointStorage(database, "run", chain_id="gate")
    second = CosmosCheckpointStorage(database, "run", chain_id="gate")
    root = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
    await first.save(root)
    left = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g", previous_checkpoint_id=root.checkpoint_id)
    right = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g", previous_checkpoint_id=root.checkpoint_id)
    results = await asyncio.gather(first.save(left), second.save(right), return_exceptions=True)
    assert sum(isinstance(result, str) for result in results) == 1
    assert sum(isinstance(result, CheckpointConflict) for result in results) == 1
    with pytest.raises(CheckpointConflict):
        await first.load(root.checkpoint_id)
    lineage = await first.list_checkpoint_ids(workflow_name="w")
    assert len(lineage) == 2 and lineage[0] == root.checkpoint_id
    assert lineage[1] in {left.checkpoint_id, right.checkpoint_id}
    assert await first.delete("missing") is False
    with pytest.raises(CheckpointConflict, match="deletion is disabled"):
        await first.delete(root.checkpoint_id)


@pytest.mark.asyncio
async def test_large_checkpoint_is_chunked_and_corruption_fails_closed():
    database = _CosmosDouble()
    storage = CosmosCheckpointStorage(database, "run", chain_id="gate")
    checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g", state={"large": "x" * 1_600_000})
    await storage.save(checkpoint)
    chunks = [item for item in database.items.values() if item.get("kind") == "checkpoint_chunk"]
    assert len(chunks) >= 2
    assert all(len(item["data"]) < 2_000_000 for item in chunks)
    assert (await storage.get_latest(workflow_name="w")).state == checkpoint.state
    chunks[0]["data"] = "eA=="
    with pytest.raises(CheckpointIntegrityError, match="hash mismatch"):
        await storage.get_latest(workflow_name="w")


@pytest.mark.asyncio
async def test_partial_chunk_write_never_publishes_a_checkpoint():
    database = _CosmosDouble()
    database.fail_chunk_index = 1
    storage = CosmosCheckpointStorage(database, "run", chain_id="gate")
    checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g", state={"large": "x" * 1_600_000})
    with pytest.raises(RuntimeError, match="partial write"):
        await storage.save(checkpoint)
    assert await storage.get_latest(workflow_name="w") is None
    assert any(item.get("kind") == "checkpoint_chunk" for item in database.items.values())
    with pytest.raises(Exception, match="persistence failed"):
        storage.ensure_healthy()


@pytest.mark.asyncio
async def test_incompatible_checkpoint_schema_is_rejected():
    database = _CosmosDouble()
    storage = CosmosCheckpointStorage(database, "run", chain_id="gate")
    checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
    await storage.save(checkpoint)
    manifest = next(item for item in database.items.values() if item.get("kind") == "checkpoint_manifest")
    manifest["schema_version"] = "legacy"
    with pytest.raises(CheckpointIntegrityError):
        await storage.get_latest(workflow_name="w")
    with pytest.raises(CheckpointIntegrityError):
        await CosmosCheckpointStorage(database, "other-run", chain_id="other-gate").save(
            WorkflowCheckpoint(
                workflow_name="w", graph_signature_hash="g", metadata={"schema_version": "legacy"}
            )
        )


@pytest.mark.asyncio
async def test_native_agent_session_is_bound_to_checkpoint_and_rejects_another_session():
    database = _CosmosDouble()
    owner_session = AgentSession(session_id="session-one")
    owner = CosmosCheckpointStorage(database, "run", chain_id="gate", agent_session=owner_session)
    checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
    await owner.save(checkpoint)
    restored = await owner.get_latest(workflow_name="w")
    assert restored.metadata["agent_session_id"] == owner_session.session_id
    wrong = CosmosCheckpointStorage(
        database, "run", chain_id="gate", agent_session=AgentSession(session_id="session-two")
    )
    with pytest.raises(CheckpointIntegrityError):
        await wrong.claim_resume(checkpoint.checkpoint_id)
    with pytest.raises(CheckpointIntegrityError):
        await CosmosCheckpointStorage(database, "run", chain_id="gate").get_latest(workflow_name="w")
    with pytest.raises(CheckpointIntegrityError):
        await CosmosCheckpointStorage(
            database, "new-run", chain_id="gate", agent_session=owner_session
        ).save(
            WorkflowCheckpoint(
                workflow_name="w", graph_signature_hash="g", metadata={"agent_session_id": "session-two"}
            )
        )


@pytest.mark.parametrize(
    "environment,expected",
    [
        ({}, "cosmos"),
        (
            {"FINAGENT_CHECKPOINT_STORAGE": "file", "ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "local"},
            "file",
        ),
    ],
)
def test_file_checkpoint_backend_requires_explicit_local_opt_in(environment, expected):
    assert checkpoint_backend_from_environment(environment) == expected


@pytest.mark.parametrize(
    "environment",
    [
        {"FINAGENT_CHECKPOINT_STORAGE": "file"},
        {"FINAGENT_CHECKPOINT_STORAGE": "file", "ACCEL_PROFILE": "local"},
        {"FINAGENT_CHECKPOINT_STORAGE": "file", "ACCEL_PROFILE": "production"},
        {"FINAGENT_CHECKPOINT_STORAGE": "file", "ACCEL_PROFILE": "local", "OBS_ENVIRONMENT": "production"},
        {"FINAGENT_CHECKPOINT_STORAGE": "memory", "ACCEL_PROFILE": "local"},
    ],
)
def test_file_checkpoint_backend_refuses_unsafe_or_unknown_profiles(environment):
    with pytest.raises(ValueError):
        checkpoint_backend_from_environment(environment)


@pytest.mark.asyncio
async def test_native_file_checkpoint_payload_survives_restart_with_cosmos_audit_and_claims():
    root = Path(".p03-final-source") / f"native-file-{uuid.uuid4().hex}"
    database = _CosmosDouble()
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "step_approval",
        "target": "step", "payload_sha256": "a" * 64,
    }
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    try:
        initial = DurableApprovalWorkflow(database, checkpoint_backend="file", file_root=str(root))
        await initial.prepare(**binding)
        assert list(root.rglob("*.json"))
        assert not any(item.get("kind") == "checkpoint_chunk" for item in database.items.values())
        wrong_backend = DurableApprovalWorkflow(database)
        with pytest.raises(CheckpointIntegrityError):
            await wrong_backend.decide(**binding, approved=True, actor=actor)
        assert await initial.get_record(**binding) is None
        restarted = DurableApprovalWorkflow(database, checkpoint_backend="file", file_root=str(root))
        record = await restarted.decide(**binding, approved=True, actor=actor)
        assert record.approver_oid == "owner" and record.decision == "approved"
        with pytest.raises(ApprovalReplayError):
            await initial.decide(**binding, approved=True, actor=actor)
        assert any(key[0] == "hitl_approval_audit" for key in database.items)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_missing_local_file_never_falls_back_to_another_backend():
    root = Path(".p03-final-source") / f"missing-file-{uuid.uuid4().hex}"
    database = _CosmosDouble()
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "plan_approval",
        "target": "plan", "payload_sha256": "a" * 64,
    }
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    try:
        service = DurableApprovalWorkflow(database, checkpoint_backend="file", file_root=str(root))
        await service.prepare(**binding)
        for path in root.rglob("*.json"):
            path.unlink()
        with pytest.raises(CheckpointIntegrityError, match="unavailable"):
            await service.decide(**binding, approved=True, actor=actor)
        assert await service.get_record(**binding) is None
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_tampered_local_checkpoint_is_not_decided():
    root = Path(".p03-final-source") / f"tampered-file-{uuid.uuid4().hex}"
    database = _CosmosDouble()
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "step_approval",
        "target": "step", "payload_sha256": "a" * 64,
    }
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    try:
        service = DurableApprovalWorkflow(database, checkpoint_backend="file", file_root=str(root))
        await service.prepare(**binding)
        storage = await service._storage(service._binding(**binding))
        head = await storage._head()
        path = storage._file_store._validate_file_path(head["current_checkpoint_id"])
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(CheckpointIntegrityError, match="hash mismatch"):
            await service.decide(**binding, approved=True, actor=actor)
        assert await service.get_record(**binding) is None
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_file_checkpoint_mode_never_bypasses_audit_failure():
    root = Path(".p03-final-source") / f"audit-file-{uuid.uuid4().hex}"
    database = _CosmosDouble()
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "step_approval",
        "target": "step", "payload_sha256": "a" * 64,
    }
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    called = False

    async def action():
        nonlocal called
        called = True

    try:
        service = DurableApprovalWorkflow(database, checkpoint_backend="file", file_root=str(root))
        await service.prepare(**binding)
        database.fail_audit = True
        with pytest.raises(Exception):
            await service.decide(**binding, approved=True, actor=actor, after_audit=action)
        assert not called
        database.fail_audit = False
        assert await service.get_record(**binding) is None
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_resume_load_requires_an_explicit_winning_claim():
    database = _CosmosDouble()
    storage = CosmosCheckpointStorage(database, "run", chain_id="gate")
    checkpoint = WorkflowCheckpoint(workflow_name="w", graph_signature_hash="g")
    await storage.save(checkpoint)
    with pytest.raises(CheckpointConflict, match="not been claimed"):
        await storage.load(checkpoint.checkpoint_id)
    await storage.claim_resume(checkpoint.checkpoint_id)
    assert (await storage.load(checkpoint.checkpoint_id)).checkpoint_id == checkpoint.checkpoint_id


@pytest.mark.asyncio
async def test_real_gate_records_validated_actor_and_rejects_replay_and_wrong_session():
    database = _CosmosDouble()
    initial = DurableApprovalWorkflow(database)
    binding = {
        "run_id": "plan",
        "session_id": "session",
        "kind": "step_approval",
        "target": "step",
        "payload_sha256": "a" * 64,
    }
    await initial.prepare(**binding)
    after_restart = DurableApprovalWorkflow(database)
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    with pytest.raises(ValueError, match="different session"):
        await after_restart.decide(**{**binding, "session_id": "other"}, approved=True, actor=actor)
    record = await after_restart.decide(**binding, approved=True, actor=actor)
    assert record.approver_oid == "owner"
    assert record.identity_assurance == "backend_validated_jwt"
    assert record.token_claims_sha256 == "b" * 64
    assert record.decision == "approved"
    assert record.agent_session_id == "session"
    assert await initial.get_record(**binding) == record
    with pytest.raises(ApprovalReplayError):
        await initial.decide(**binding, approved=True, actor=actor)


@pytest.mark.asyncio
async def test_missing_gate_is_not_recreated_by_a_decision():
    database = _CosmosDouble()
    service = DurableApprovalWorkflow(database)
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    with pytest.raises(CheckpointConflict, match="missing"):
        await service.decide(
            run_id="plan", session_id="session", kind="step_approval", target="step",
            payload_sha256="a" * 64, approved=True, actor=actor,
        )
    assert database.items == {}


@pytest.mark.asyncio
async def test_planner_graph_pauses_and_resumes_after_reconstruction_without_replanning():
    database = _CosmosDouble()
    initial = DurableApprovalWorkflow(database)
    calls = 0

    async def produce():
        nonlocal calls
        calls += 1
        return "a" * 64

    await initial.prepare_initial_plan(run_id="plan", session_id="session", produce=produce)
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    after_restart = DurableApprovalWorkflow(database)
    record = await after_restart.decide(
        run_id="plan", session_id="session", kind="plan_approval", target="plan",
        payload_sha256="a" * 64, approved=True, actor=actor,
    )
    assert record.decision == "approved"
    assert calls == 1


@pytest.mark.asyncio
async def test_audit_write_failure_never_yields_an_approval():
    database = _CosmosDouble()
    service = DurableApprovalWorkflow(database)
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "plan_approval",
        "target": "plan", "payload_sha256": "a" * 64,
    }
    await service.prepare(**binding)
    database.fail_audit = True
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    with pytest.raises(Exception):
        await service.decide(**binding, approved=True, actor=actor)
    database.fail_audit = False
    assert await service.get_record(**binding) is None
    with pytest.raises(CheckpointConflict):
        await DurableApprovalWorkflow(database).decide(**binding, approved=True, actor=actor)


@pytest.mark.asyncio
async def test_telemetry_failure_does_not_block_audit(monkeypatch):
    from accelerator_common.hitl import workflow

    def failed_trace(*_args):
        raise RuntimeError("telemetry unavailable")

    monkeypatch.setattr(workflow, "current_trace_link", failed_trace)
    service = DurableApprovalWorkflow(_CosmosDouble())
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    await service.prepare(
        run_id="plan", session_id="session", kind="plan_approval", target="plan", payload_sha256="a" * 64
    )
    record = await service.decide(
        run_id="plan", session_id="session", kind="plan_approval", target="plan",
        payload_sha256="a" * 64, approved=True, actor=actor,
    )
    assert record.request_trace.is_sentinel and record.decision_trace.is_sentinel


@pytest.mark.asyncio
async def test_sensitive_telemetry_does_not_produce_an_off_audit_record(monkeypatch):
    from types import SimpleNamespace
    from accelerator_common.hitl import workflow

    monkeypatch.setattr(workflow, "current_handle", lambda: SimpleNamespace(sensitive_data=True))
    database = _CosmosDouble()
    service = DurableApprovalWorkflow(database)
    binding = {
        "run_id": "plan", "session_id": "session", "kind": "plan_approval",
        "target": "plan", "payload_sha256": "a" * 64,
    }
    actor = ApprovalActor(
        oid="owner", tenant_id="tenant", identity_assurance="backend_validated_jwt",
        token_claims_sha256="b" * 64,
    )
    await service.prepare(**binding)
    with pytest.raises(Exception):
        await service.decide(**binding, approved=True, actor=actor)
    assert await service.get_record(**binding) is None


@pytest.mark.asyncio
async def test_workflow_lock_serializes_processes_and_does_not_release_uncertain_work():
    database = _CosmosDouble()
    first = WorkflowLease(database, "plan")
    async with first:
        with pytest.raises(WorkflowBusyError):
            async with WorkflowLease(database, "plan"):
                pass
    async with WorkflowLease(database, "plan") as second:
        second.unsafe = True
    with pytest.raises(WorkflowBusyError):
        async with WorkflowLease(database, "plan"):
            pass
