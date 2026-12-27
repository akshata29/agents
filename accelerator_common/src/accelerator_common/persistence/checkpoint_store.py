"""MAF checkpoint storage with immutable chunks and a conditional chain head."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from agent_framework import AgentSession, FileCheckpointStorage, WorkflowCheckpoint, WorkflowCheckpointException
from agent_framework._workflows._checkpoint import _encode_checkpoint_for_storage
from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value

from .containers import MAF_CHECKPOINTS

SCHEMA_VERSION = "maf-1.28"
# Base64 plus Cosmos JSON overhead stays comfortably below the 2 MB item limit.
_CHUNK_BYTES = 1024 * 1024


class CheckpointConflict(WorkflowCheckpointException):
    """The checkpoint was superseded, claimed, or concurrently changed."""


class CheckpointIntegrityError(WorkflowCheckpointException):
    """A checkpoint is incomplete, corrupted, or uses an incompatible schema."""


def _id(prefix: str, value: str) -> str:
    return f"{prefix}-{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def _is_conflict(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) in (409, 412)


def checkpoint_backend_from_environment(env: Mapping[str, str]) -> str:
    """Require an explicit local profile for the native file checkpoint payload option."""
    backend = (env.get("FINAGENT_CHECKPOINT_STORAGE") or "cosmos").strip().lower()
    if backend not in {"cosmos", "file"}:
        raise ValueError("FINAGENT_CHECKPOINT_STORAGE must be cosmos or file")
    if backend == "file" and (
        (env.get("ACCEL_PROFILE") or "").strip().lower() != "local"
        or (env.get("OBS_ENVIRONMENT") or "").strip().lower() != "local"
    ):
        raise ValueError("File checkpoint storage requires ACCEL_PROFILE=local and OBS_ENVIRONMENT=local")
    return backend


class CosmosCheckpointStorage:
    """One named checkpoint chain within a workflow-run partition.

    Chunks and manifests are create-only. A conditional head replacement publishes
    the complete manifest, so an uncertain partial write is never read as a
    committed checkpoint. A resume claim is held until explicitly completed;
    it is not automatically released after a process crash.
    """

    def __init__(
        self,
        store: Any,
        workflow_run_id: str,
        *,
        chain_id: str,
        container: str = MAF_CHECKPOINTS.name,
        agent_session: AgentSession | None = None,
    ) -> None:
        if not workflow_run_id or not chain_id:
            raise ValueError("workflow_run_id and chain_id are required")
        self.store = store
        self.workflow_run_id = workflow_run_id
        self.chain_id = chain_id
        self.container = container
        if agent_session is not None and not agent_session.session_id:
            raise ValueError("A native AgentSession must have an identifier")
        self.agent_session = agent_session
        self.head_id = _id("head", chain_id)
        self._claim_token: str | None = None
        self.last_save_error: Exception | None = None

    def _base(self, item_id: str, kind: str) -> dict[str, Any]:
        item = {
            "id": item_id,
            "workflow_run_id": self.workflow_run_id,
            "chain_id": self.chain_id,
            "schema_version": SCHEMA_VERSION,
            "kind": kind,
        }
        if self.agent_session is not None:
            item["agent_session_id"] = self.agent_session.session_id
        return item

    def _validate_item(self, item: dict[str, Any], kind: str) -> None:
        if (
            item.get("schema_version") != SCHEMA_VERSION
            or item.get("workflow_run_id") != self.workflow_run_id
            or item.get("chain_id") != self.chain_id
            or item.get("kind") != kind
            or item.get("agent_session_id") != (
                self.agent_session.session_id if self.agent_session is not None else None
            )
        ):
            raise CheckpointIntegrityError("Incompatible checkpoint metadata")

    async def _head(self, *, create: bool = False) -> dict[str, Any] | None:
        head = await self.store.read(self.container, self.head_id, self.workflow_run_id)
        if head is None and create:
            body = {
                **self._base(self.head_id, "checkpoint_head"),
                "current_checkpoint_id": None,
                "claim_token": None,
                "completed": False,
            }
            try:
                head = await self.store.create(self.container, body)
            except Exception as exc:
                if not _is_conflict(exc):
                    raise
                head = await self.store.read(self.container, self.head_id, self.workflow_run_id)
        if head is not None:
            self._validate_item(head, "checkpoint_head")
            if not head.get("_etag"):
                raise CheckpointIntegrityError("Checkpoint head has no ETag")
        return head

    async def _replace_head(self, head: dict[str, Any], **changes: Any) -> dict[str, Any]:
        etag = head["_etag"]
        body = {key: value for key, value in head.items() if not key.startswith("_")}
        body.update(changes)
        try:
            return await self.store.replace_if_match(self.container, body, etag)
        except Exception as exc:
            if _is_conflict(exc):
                raise CheckpointConflict("Checkpoint changed concurrently") from None
            raise

    async def save(self, checkpoint: WorkflowCheckpoint) -> str:
        """Write and atomically publish a native MAF checkpoint."""
        try:
            return await self._save(checkpoint)
        except Exception as exc:
            # MAF 1.28 logs and swallows automatic checkpoint failures. Callers
            # must inspect this after each run before treating a gate as durable.
            self.last_save_error = exc
            raise

    async def _save(self, checkpoint: WorkflowCheckpoint) -> str:
        if checkpoint.metadata.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise CheckpointIntegrityError("Incompatible checkpoint payload schema")
        expected_session_id = self.agent_session.session_id if self.agent_session is not None else None
        if checkpoint.metadata.get("agent_session_id", expected_session_id) != expected_session_id:
            raise CheckpointIntegrityError("Checkpoint belongs to a different AgentSession")
        head = await self._head(create=True)
        assert head is not None
        if head["completed"] or head["current_checkpoint_id"] != checkpoint.previous_checkpoint_id:
            raise CheckpointConflict("Checkpoint parent is stale")
        if head.get("claim_token") and head["claim_token"] != self._claim_token:
            raise CheckpointConflict("Checkpoint chain is claimed by another resume")

        metadata = {**checkpoint.metadata, "schema_version": SCHEMA_VERSION}
        if self.agent_session is not None:
            metadata["agent_session_id"] = self.agent_session.session_id
        versioned = replace(checkpoint, metadata=metadata)
        encoded = _encode_checkpoint_for_storage(versioned, frozenset())
        payload = json.dumps(encoded, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        checkpoint_id = str(checkpoint.checkpoint_id)
        chunks = [payload[index : index + _CHUNK_BYTES] for index in range(0, len(payload), _CHUNK_BYTES)]
        for index, chunk in enumerate(chunks):
            await self.store.create(
                self.container,
                {
                    **self._base(_id("chunk", f"{checkpoint_id}:{index}"), "checkpoint_chunk"),
                    "checkpoint_id": checkpoint_id,
                    "index": index,
                    "data": base64.b64encode(chunk).decode("ascii"),
                },
            )
        await self.store.create(
            self.container,
            {
                **self._base(_id("checkpoint", checkpoint_id), "checkpoint_manifest"),
                "checkpoint_id": checkpoint_id,
                "previous_checkpoint_id": checkpoint.previous_checkpoint_id,
                "workflow_name": checkpoint.workflow_name,
                "chunk_count": len(chunks),
                "payload_sha256": digest,
                "payload_size": len(payload),
            },
        )
        await self._replace_head(head, current_checkpoint_id=checkpoint_id)
        return checkpoint_id

    async def _read_checkpoint(self, checkpoint_id: str) -> WorkflowCheckpoint:
        manifest = await self.store.read(
            self.container, _id("checkpoint", checkpoint_id), self.workflow_run_id
        )
        if manifest is None:
            raise CheckpointIntegrityError("Checkpoint manifest is missing")
        self._validate_item(manifest, "checkpoint_manifest")
        if manifest.get("checkpoint_id") != checkpoint_id:
            raise CheckpointIntegrityError("Checkpoint identifier mismatch")
        count = manifest.get("chunk_count")
        if not isinstance(count, int) or count < 1:
            raise CheckpointIntegrityError("Invalid checkpoint chunk count")
        chunks: list[bytes] = []
        for index in range(count):
            chunk = await self.store.read(
                self.container, _id("chunk", f"{checkpoint_id}:{index}"), self.workflow_run_id
            )
            if chunk is None:
                raise CheckpointIntegrityError("Checkpoint chunk is missing")
            self._validate_item(chunk, "checkpoint_chunk")
            if chunk.get("checkpoint_id") != checkpoint_id or chunk.get("index") != index:
                raise CheckpointIntegrityError("Checkpoint chunk order mismatch")
            try:
                chunks.append(base64.b64decode(chunk["data"], validate=True))
            except (KeyError, ValueError, TypeError):
                raise CheckpointIntegrityError("Invalid checkpoint chunk") from None
        payload = b"".join(chunks)
        if (
            len(payload) != manifest.get("payload_size")
            or hashlib.sha256(payload).hexdigest() != manifest.get("payload_sha256")
        ):
            raise CheckpointIntegrityError("Checkpoint content hash mismatch")
        try:
            decoded = decode_checkpoint_value(json.loads(payload), allowed_types=frozenset())
            checkpoint = WorkflowCheckpoint.from_dict(decoded)
        except Exception as exc:
            raise CheckpointIntegrityError("Checkpoint could not be decoded") from exc
        if (
            checkpoint.checkpoint_id != checkpoint_id
            or checkpoint.workflow_name != manifest.get("workflow_name")
            or checkpoint.previous_checkpoint_id != manifest.get("previous_checkpoint_id")
            or checkpoint.metadata.get("schema_version") != SCHEMA_VERSION
            or (
                self.agent_session is not None
                and checkpoint.metadata.get("agent_session_id") != self.agent_session.session_id
            )
        ):
            raise CheckpointIntegrityError("Checkpoint content does not match manifest")
        return checkpoint

    async def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        """Load a resume point only after this storage instance claimed it."""
        head = await self._head()
        if (
            head is None
            or head["current_checkpoint_id"] != checkpoint_id
            or head.get("completed")
            or not self._claim_token
            or head.get("claim_token") != self._claim_token
        ):
            raise CheckpointConflict("Checkpoint is stale or has not been claimed by this resume")
        return await self._read_checkpoint(checkpoint_id)

    async def claim_resume(self, checkpoint_id: str) -> None:
        """Claim a pending checkpoint once across all application processes."""
        head = await self._head()
        if (
            head is None
            or head["current_checkpoint_id"] != checkpoint_id
            or head.get("claim_token")
            or head.get("completed")
        ):
            raise CheckpointConflict("Checkpoint is stale or already claimed")
        token = uuid.uuid4().hex
        await self._replace_head(head, claim_token=token)
        self._claim_token = token

    async def finish_resume(self) -> None:
        """Mark this claimed gate consumed without removing its checkpoint."""
        head = await self._head()
        if head is None or not self._claim_token or head.get("claim_token") != self._claim_token:
            raise CheckpointConflict("Checkpoint claim is no longer owned")
        await self._replace_head(head, completed=True)

    def ensure_healthy(self) -> None:
        if self.last_save_error is not None:
            raise WorkflowCheckpointException("Checkpoint persistence failed") from self.last_save_error

    async def get_latest(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        """Return the latest committed checkpoint for read-only inspection."""
        head = await self._head()
        if head is None or head["current_checkpoint_id"] is None:
            return None
        checkpoint = await self._read_checkpoint(head["current_checkpoint_id"])
        return checkpoint if checkpoint.workflow_name == workflow_name else None

    async def get_resumable(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        """Inspect the current checkpoint while enforcing its claim state."""
        head = await self._head()
        if head is None or head["current_checkpoint_id"] is None:
            return None
        if head.get("completed") or (head.get("claim_token") and head["claim_token"] != self._claim_token):
            raise CheckpointConflict("Checkpoint is already claimed or consumed")
        checkpoint = await self._read_checkpoint(head["current_checkpoint_id"])
        return checkpoint if checkpoint.workflow_name == workflow_name else None

    async def list_checkpoints(self, *, workflow_name: str) -> list[WorkflowCheckpoint]:
        """List the committed lineage; listing does not grant permission to resume it."""
        head = await self._head()
        checkpoint_id = head["current_checkpoint_id"] if head else None
        checkpoints: list[WorkflowCheckpoint] = []
        seen: set[str] = set()
        while checkpoint_id is not None:
            if checkpoint_id in seen:
                raise CheckpointIntegrityError("Checkpoint lineage contains a cycle")
            seen.add(checkpoint_id)
            checkpoint = await self._read_checkpoint(checkpoint_id)
            if checkpoint.workflow_name != workflow_name:
                return []
            checkpoints.append(checkpoint)
            checkpoint_id = checkpoint.previous_checkpoint_id
        checkpoints.reverse()
        return checkpoints

    async def list_checkpoint_ids(self, *, workflow_name: str) -> list[str]:
        return [checkpoint.checkpoint_id for checkpoint in await self.list_checkpoints(workflow_name=workflow_name)]

    async def delete(self, checkpoint_id: str) -> bool:
        item = await self.store.read(
            self.container, _id("checkpoint", checkpoint_id), self.workflow_run_id
        )
        if item is None:
            return False
        self._validate_item(item, "checkpoint_manifest")
        raise CheckpointConflict("Checkpoint deletion is disabled; retention is managed by Cosmos TTL")


class LocalFileCheckpointStorage(CosmosCheckpointStorage):
    """Explicit local payload storage with Cosmos-backed claims and audit coordination.

    The native MAF file store holds checkpoint payloads on one workstation.
    Cosmos still holds the conditional head, manifest, session state and audit;
    this is not an offline or production failover.
    """

    def __init__(
        self,
        store: Any,
        workflow_run_id: str,
        *,
        chain_id: str,
        agent_session: AgentSession,
        root: str | Path = ".finagent-checkpoints",
    ) -> None:
        super().__init__(store, workflow_run_id, chain_id=chain_id, agent_session=agent_session)
        path = Path(root)
        if path.is_absolute() or ".." in path.parts or not path.resolve().is_relative_to(Path.cwd().resolve()):
            raise ValueError("Local checkpoint directory must be inside the current working directory")
        chain_dir = path / _id("run", workflow_run_id) / _id("chain", chain_id)
        if not chain_dir.resolve().is_relative_to(Path.cwd().resolve()):
            raise ValueError("Local checkpoint directory must be inside the current working directory")
        self._file_store = FileCheckpointStorage(chain_dir)

    async def _save(self, checkpoint: WorkflowCheckpoint) -> str:
        if checkpoint.metadata.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise CheckpointIntegrityError("Incompatible checkpoint payload schema")
        if checkpoint.metadata.get("agent_session_id", self.agent_session.session_id) != self.agent_session.session_id:
            raise CheckpointIntegrityError("Checkpoint belongs to a different AgentSession")
        head = await self._head(create=True)
        assert head is not None
        if head["completed"] or head["current_checkpoint_id"] != checkpoint.previous_checkpoint_id:
            raise CheckpointConflict("Checkpoint parent is stale")
        if head.get("claim_token") and head["claim_token"] != self._claim_token:
            raise CheckpointConflict("Checkpoint chain is claimed by another resume")
        versioned = replace(
            checkpoint,
            metadata={
                **checkpoint.metadata,
                "schema_version": SCHEMA_VERSION,
                "agent_session_id": self.agent_session.session_id,
            },
        )
        await self._file_store.save(versioned)
        path = self._file_store._validate_file_path(versioned.checkpoint_id)
        payload = await asyncio.to_thread(path.read_bytes)
        await self.store.create(
            self.container,
            {
                **self._base(_id("checkpoint", versioned.checkpoint_id), "checkpoint_manifest"),
                "checkpoint_id": versioned.checkpoint_id,
                "previous_checkpoint_id": versioned.previous_checkpoint_id,
                "workflow_name": versioned.workflow_name,
                "storage_format": "local_file",
                "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "payload_size": len(payload),
            },
        )
        await self._replace_head(head, current_checkpoint_id=versioned.checkpoint_id)
        return versioned.checkpoint_id

    async def _read_checkpoint(self, checkpoint_id: str) -> WorkflowCheckpoint:
        manifest = await self.store.read(self.container, _id("checkpoint", checkpoint_id), self.workflow_run_id)
        if manifest is None:
            raise CheckpointIntegrityError("Checkpoint manifest is missing")
        self._validate_item(manifest, "checkpoint_manifest")
        if manifest.get("storage_format") != "local_file" or manifest.get("checkpoint_id") != checkpoint_id:
            raise CheckpointIntegrityError("Checkpoint is not a local-file checkpoint")
        path = self._file_store._validate_file_path(checkpoint_id)
        try:
            payload = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise CheckpointIntegrityError("Local checkpoint payload is unavailable") from exc
        if len(payload) != manifest.get("payload_size") or hashlib.sha256(payload).hexdigest() != manifest.get(
            "payload_sha256"
        ):
            raise CheckpointIntegrityError("Local checkpoint content hash mismatch")
        try:
            decoded = decode_checkpoint_value(json.loads(payload), allowed_types=frozenset())
            checkpoint = WorkflowCheckpoint.from_dict(decoded)
        except Exception as exc:
            raise CheckpointIntegrityError("Local checkpoint could not be decoded") from exc
        if (
            checkpoint.checkpoint_id != checkpoint_id
            or checkpoint.workflow_name != manifest.get("workflow_name")
            or checkpoint.previous_checkpoint_id != manifest.get("previous_checkpoint_id")
            or checkpoint.metadata.get("schema_version") != SCHEMA_VERSION
            or checkpoint.metadata.get("agent_session_id") != self.agent_session.session_id
        ):
            raise CheckpointIntegrityError("Local checkpoint content does not match manifest")
        return checkpoint
