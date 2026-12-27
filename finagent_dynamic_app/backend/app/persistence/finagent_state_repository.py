"""FinAgent state repository - the domain facade over the shared accelerator Cosmos store.

This module replaces the former ``cosmos_memory.CosmosMemoryStore`` (P02-T02: retire the duplicated
Cosmos plumbing). The generic parts (async client lifecycle, keyless-credential rule, create / upsert /
read / delete / query) live in ``accelerator_common.persistence.cosmos_store.CosmosStore``. What is
left here is only what is FinAgent-specific:

* typed ``Session`` / ``Plan`` / ``Step`` / ``AgentMessage`` reads and writes,
* ``user_id`` isolation filters, and
* the temporary read-only fallback to the legacy container while old data is still in use.

Contract (each point is covered by ``tests/test_state_repository.py``)
----------------------------------------------------------------------
* Only ``session`` / ``plan`` / ``step`` / ``message`` documents are ever read. ``data_type`` is the
  closed set of the ``DataType`` enum, which has no checkpoint member, so legacy checkpoints can
  never be loaded through this class.
* Every write and every delete goes to the *state* container (``state_container_name``; when it is not
  set or equals ``container_name`` there is a single container and no fallback). The legacy container
  is never written to, never deleted from and never created. Containers are never created here at
  all - container lifecycle belongs to infrastructure.
* SQL text is assembled only from closed allow-lists of field names (see ``_FILTER_FIELDS`` and
  ``_ORDER_FIELDS``); every value is a bound query parameter.
* A failing query raises. It is never reported as "no results".

Dual-read semantics
-------------------
A document that exists in the state container always wins over a legacy document with the same ``id``,
even when the two copies would sort differently or the state copy would not match the filter. Reads
are logically ``(state documents) UNION (legacy documents whose id is absent from the state
container)``, ordered and then windowed (``OFFSET``/``LIMIT``) *once*, over that union. Applying
``OFFSET``/``LIMIT`` inside each source and again after merging (what the previous implementation did)
discards rows before they can be ranked, so a page could skip or repeat documents. The algorithm in
``_select_dual`` instead fetches the first ``offset + limit`` rows of the state container, pages the
legacy container until ``offset + limit`` rows that are *not* shadowed by a state copy have been kept,
merges those and slices once.

Known limitations (also recorded in the implementation record)
---------------------------------------------------------------
* Session deletion is refused while legacy documents remain, rather than reporting success while
  the read-only fallback still returns them (rule L-5). There are no tombstones or legacy deletes.
* Rows that tie on the sort key are ordered by ``id`` across sources; their order *within* one source
  is whatever Cosmos returns. Adding ``c.id`` as a second ``ORDER BY`` would need a composite index.
* The legacy container is paged with ``OFFSET``, whose RU cost grows with depth. Legacy data is finite
  and frozen, so this is accepted for the migration window.
* Reads are cross-partition: the legacy container's partition key is not known to this code.
* ``id`` is treated as globally unique (the application generates GUIDs).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type, TypeVar

from accelerator_common.identity.credentials import build_async_credential
from accelerator_common.persistence.cosmos_store import CosmosStore

from app.models.task_models import (
    AgentMessage,
    BaseDataModel,
    DataType,
    Plan,
    Session,
    Step,
    StepStatus,
)

logger = logging.getLogger(__name__)

ModelT = TypeVar("ModelT", bound=BaseDataModel)

# Closed vocabularies. Identifiers that are interpolated into SQL come only from these sets.
_DATA_TYPES = frozenset(member.value for member in DataType)
_FILTER_FIELDS = frozenset({"id", "session_id", "plan_id", "step_id", "user_id"})
_ORDER_FIELDS = frozenset({"timestamp", "created_at"})

# Legacy paging: page size is ``offset + limit`` bounded to this range.
_MIN_LEGACY_PAGE = 25
_MAX_PAGE = 500


class LegacySessionReadOnlyError(RuntimeError):
    """A session cannot be deleted while its read-only legacy records remain."""


def _serialize_datetime(obj: Any) -> Any:
    """Recursively convert ``datetime`` objects to ISO-8601 strings."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {key: _serialize_datetime(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_serialize_datetime(item) for item in obj]
    return obj


def _validate_data_type(data_type: Any) -> str:
    value = data_type.value if isinstance(data_type, DataType) else data_type
    if value not in _DATA_TYPES:
        raise ValueError(
            f"Unsupported data_type {value!r}: only {sorted(_DATA_TYPES)} documents are readable"
        )
    return value


def _validate_window(offset: Any, limit: Any) -> Tuple[int, Optional[int]]:
    start = int(offset)
    count = None if limit is None else int(limit)
    if start < 0 or (count is not None and count < 0):
        raise ValueError("offset and limit must be non-negative")
    return start, count


def _validate_order(order_by: Optional[str]) -> None:
    if order_by is not None and order_by not in _ORDER_FIELDS:
        raise ValueError(f"Unsupported order field {order_by!r}: expected one of {sorted(_ORDER_FIELDS)}")


def _validate_filters(filters: Mapping[str, Any]) -> None:
    unknown = sorted(set(filters) - _FILTER_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported filter field(s) {unknown}: expected a subset of {sorted(_FILTER_FIELDS)}")


def _sort_key(document: Mapping[str, Any], field: str) -> Tuple[int, str, str]:
    """Sort key over raw documents: missing values first, then ISO-8601 strings (lexicographic == chronological)."""
    value = document.get(field)
    doc_id = str(document.get("id", ""))
    return (0, "", doc_id) if value is None else (1, str(value), doc_id)


def _merge_documents(
    primary: Sequence[Dict[str, Any]],
    fallback: Sequence[Dict[str, Any]],
    order_by: Optional[str],
    descending: bool,
) -> List[Dict[str, Any]]:
    merged = list(primary) + list(fallback)
    if order_by is not None:
        merged.sort(key=lambda document: _sort_key(document, order_by), reverse=descending)
    return merged


class FinAgentStateRepository:
    """FinAgent sessions, plans, steps and messages on the shared accelerator Cosmos store.

    ``container_name`` is the legacy container (the previous ``COSMOS_DB_CONTAINER``). When
    ``state_container_name`` names a different container, all writes go there and ``container_name``
    becomes a read-only fallback; otherwise ``container_name`` is the only container.
    """

    def __init__(
        self,
        endpoint: str,
        database_name: str,
        container_name: str,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        client_id: Optional[str] = None,
        state_container_name: Optional[str] = None,
    ):
        self.endpoint = endpoint
        self.database_name = database_name
        self.container_name = container_name
        self.session_id = session_id
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.state_container_name = state_container_name
        self._legacy_container_name: Optional[str] = None
        self._credential: Any = None
        self._store: Optional[CosmosStore] = None
        self._target_container_name = state_container_name or container_name
        self._initialized = asyncio.Event()
        self._init_lock = asyncio.Lock()

    # ========================================================================
    # Lifecycle
    # ========================================================================

    async def initialize(self) -> None:
        """Open the shared Cosmos store. Containers are managed by infrastructure, never created here."""
        if self._initialized.is_set():
            return
        async with self._init_lock:
            if self._initialized.is_set():
                return
            credential = None
            store = None
            try:
                credential = build_async_credential(client_id=self.client_id or None)
                store = CosmosStore(self.endpoint, self.database_name, credential)
                await store.open()
                self._credential = credential
                self._store = store
                if self._target_container_name != self.container_name:
                    self._legacy_container_name = self.container_name
                logger.info(
                    "FinAgent state repository initialized: %s/%s (legacy read-only fallback: %s)",
                    self.database_name,
                    self._target_container_name,
                    self._legacy_container_name or "none",
                )
                self._initialized.set()
            except Exception:
                if store is not None:
                    await store.close()
                if credential is not None:
                    await credential.close()
                raise

    async def ensure_initialized(self) -> None:
        if not self._initialized.is_set():
            await self.initialize()

    async def close(self) -> None:
        """Close the shared Cosmos client and then its credential."""
        store, self._store = self._store, None
        credential, self._credential = self._credential, None
        try:
            if store is not None:
                await store.close()
        finally:
            try:
                if credential is not None:
                    await credential.close()
            finally:
                self._legacy_container_name = None
                self._initialized.clear()

    async def __aenter__(self) -> "FinAgentStateRepository":
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    # ========================================================================
    # Writes (state container only)
    # ========================================================================

    async def _add_item(self, item: BaseDataModel) -> None:
        await self.ensure_initialized()
        try:
            await self._store.create(self._target_container_name, _serialize_datetime(item.model_dump()))
            logger.debug("Added item %s", item.id)
        except Exception as exc:
            logger.error("Failed to add item to Cosmos: %s", exc)
            raise

    async def _update_item(self, item: BaseDataModel) -> None:
        await self.ensure_initialized()
        try:
            await self._store.upsert(self._target_container_name, _serialize_datetime(item.model_dump()))
            logger.debug("Updated item %s", item.id)
        except Exception as exc:
            logger.error("Failed to update item: %s", exc)
            raise

    # ========================================================================
    # Reads
    # ========================================================================

    def _scoped(self, filters: Dict[str, Any]) -> Dict[str, Any]:
        """Add the multi-user isolation filter when this repository was created for a user."""
        if self.user_id and "user_id" not in filters:
            return {**filters, "user_id": self.user_id}
        return filters

    @staticmethod
    def _build_query(
        data_type: str,
        filters: Mapping[str, Any],
        order_by: Optional[str],
        descending: bool,
        offset: int,
        limit: Optional[int],
    ) -> Tuple[str, List[Dict[str, Any]]]:
        _validate_filters(filters)
        _validate_order(order_by)
        clauses = ["c.data_type=@data_type"]
        parameters: List[Dict[str, Any]] = [{"name": "@data_type", "value": data_type}]
        for field, value in filters.items():
            clauses.append(f"c.{field}=@{field}")
            parameters.append({"name": f"@{field}", "value": value})
        query = "SELECT * FROM c WHERE " + " AND ".join(clauses)
        if order_by is not None:
            query += f" ORDER BY c.{order_by} {'DESC' if descending else 'ASC'}"
        if limit is not None:
            # offset/limit were coerced to non-negative ints by _validate_window.
            query += f" OFFSET {offset} LIMIT {limit}"
        return query, parameters

    async def _query_documents(
        self,
        container: str,
        data_type: str,
        filters: Mapping[str, Any],
        order_by: Optional[str],
        descending: bool,
        offset: int,
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        """Run one windowed query against one container. Without a limit the offset is applied locally."""
        query, parameters = self._build_query(data_type, filters, order_by, descending, offset, limit)
        documents = await self._store.query(container, query, parameters)
        if limit is None and offset:
            return documents[offset:]
        return documents

    async def _without_state_copies(
        self, documents: Sequence[Dict[str, Any]], known_ids: set
    ) -> List[Dict[str, Any]]:
        """Drop legacy documents shadowed by a document with the same id in the state container.

        ``known_ids`` are ids already known to exist there (the state documents just fetched), so only
        the remaining ids need an existence query. The query is by id only and returns only ids, so it
        cannot expose a state document that the caller's filter would exclude.
        """
        candidates = [document for document in documents if document.get("id") not in known_ids]
        ids = [document.get("id") for document in candidates]
        present: set = set()
        for start in range(0, len(ids), _MAX_PAGE):
            rows = await self._store.query(
                self._target_container_name,
                "SELECT c.id FROM c WHERE ARRAY_CONTAINS(@ids, c.id)",
                [{"name": "@ids", "value": ids[start : start + _MAX_PAGE]}],
            )
            present.update(row.get("id") for row in rows)
        return [document for document in candidates if document.get("id") not in present]

    async def _select_dual(
        self,
        data_type: str,
        filters: Mapping[str, Any],
        order_by: Optional[str],
        descending: bool,
        offset: int,
        limit: Optional[int],
    ) -> List[Dict[str, Any]]:
        """State container first, read-only legacy fallback second, ordered and windowed exactly once."""
        target = self._target_container_name
        legacy = self._legacy_container_name

        if limit is None:
            primary = await self._query_documents(target, data_type, filters, order_by, descending, 0, None)
            fallback = await self._query_documents(legacy, data_type, filters, order_by, descending, 0, None)
            fallback = await self._without_state_copies(fallback, {document.get("id") for document in primary})
            return _merge_documents(primary, fallback, order_by, descending)[offset:]

        wanted = offset + limit
        if wanted == 0:
            return []

        # The first ``wanted`` merged rows can only come from the first ``wanted`` rows of each source.
        primary = await self._query_documents(target, data_type, filters, order_by, descending, 0, wanted)
        known_ids = {document.get("id") for document in primary}
        page_size = min(max(wanted, _MIN_LEGACY_PAGE), _MAX_PAGE)
        kept: List[Dict[str, Any]] = []
        position = 0
        while len(kept) < wanted:
            page = await self._query_documents(legacy, data_type, filters, order_by, descending, position, page_size)
            if not page:
                break
            visible = await self._without_state_copies(page, known_ids)
            kept.extend(visible[: wanted - len(kept)])
            if len(page) < page_size:
                break
            position += page_size
        return _merge_documents(primary, kept, order_by, descending)[offset : offset + limit]

    async def _select(
        self,
        model_class: Type[ModelT],
        data_type: Any,
        *,
        filters: Dict[str, Any],
        order_by: Optional[str] = None,
        descending: bool = False,
        offset: int = 0,
        limit: Optional[int] = None,
    ) -> List[ModelT]:
        """Typed read of one ``data_type`` with state-first / legacy-fallback semantics and one window."""
        # Validate everything that is interpolated into SQL before any network activity.
        data_type_value = _validate_data_type(data_type)
        _validate_filters(filters)
        _validate_order(order_by)
        start, count = _validate_window(offset, limit)
        await self.ensure_initialized()
        if self._legacy_container_name is None:
            documents = await self._query_documents(
                self._target_container_name, data_type_value, filters, order_by, descending, start, count
            )
        else:
            documents = await self._select_dual(data_type_value, filters, order_by, descending, start, count)
        return [model_class(**document) for document in documents]

    # ========================================================================
    # Session Management
    # ========================================================================

    async def create_session(self, session: Session) -> None:
        """Create a new session (or update if it exists)."""
        await self._update_item(session)

    async def get_session(self, session_id: str) -> Optional[Session]:
        sessions = await self._select(Session, DataType.SESSION, filters=self._scoped({"session_id": session_id}))
        return sessions[0] if sessions else None

    async def update_session(self, session: Session) -> None:
        await self._update_item(session)

    async def get_all_sessions(self, limit: int = 50, user_id: Optional[str] = None) -> List[Session]:
        """Sessions for a user, most recent first. ``user_id`` overrides this repository's user."""
        effective_user_id = user_id or self.user_id
        filters = {"user_id": effective_user_id} if effective_user_id else {}
        return await self._select(
            Session, DataType.SESSION, filters=filters, order_by="created_at", descending=True, limit=limit
        )

    async def delete_session(self, session_id: str) -> None:
        """Delete state records only; refuse before mutation if legacy records would remain."""
        await self.ensure_initialized()
        if self._legacy_container_name:
            legacy_items = await self._store.query(
                self._legacy_container_name,
                "SELECT c.id FROM c WHERE c.session_id=@session_id",
                [{"name": "@session_id", "value": session_id}],
            )
            if legacy_items:
                logger.warning("Session deletion blocked by read-only legacy data: %s", session_id)
                raise LegacySessionReadOnlyError(
                    "Session contains read-only legacy data; deletion requires migration or retirement first."
                )
        items = await self._store.query(
            self._target_container_name,
            "SELECT c.id FROM c WHERE c.session_id=@session_id",
            [{"name": "@session_id", "value": session_id}],
            partition_key=session_id,
        )
        for item in items:
            await self._store.delete(self._target_container_name, item["id"], session_id)
        logger.info("Deleted session %s and %d related items", session_id, len(items))

    # ========================================================================
    # Plan Management
    # ========================================================================

    async def add_plan(self, plan: Plan) -> None:
        await self._add_item(plan)

    async def get_plan(self, plan_id: str, session_id: Optional[str] = None) -> Optional[Plan]:
        filters: Dict[str, Any] = {"id": plan_id}
        if session_id:
            filters["session_id"] = session_id
        plans = await self._select(Plan, DataType.PLAN, filters=self._scoped(filters))
        return plans[0] if plans else None

    async def get_plan_by_session(self, session_id: str) -> Optional[Plan]:
        """The most recent plan of a session."""
        plans = await self._select(
            Plan,
            DataType.PLAN,
            filters=self._scoped({"session_id": session_id}),
            order_by="timestamp",
            descending=True,
        )
        return plans[0] if plans else None

    async def get_all_plans(self, user_id: str, limit: int = 10) -> List[Plan]:
        """Plans of the explicitly given user (this repository's own user_id is not applied), newest first."""
        return await self._select(
            Plan,
            DataType.PLAN,
            filters={"user_id": user_id},
            order_by="timestamp",
            descending=True,
            limit=limit,
        )

    async def update_plan(self, plan: Plan) -> None:
        plan.revision += 1
        await self._update_item(plan)

    # ========================================================================
    # Step Management
    # ========================================================================

    async def add_step(self, step: Step) -> None:
        await self._add_item(step)

    async def get_step(self, step_id: str, session_id: str) -> Optional[Step]:
        steps = await self._select(
            Step, DataType.STEP, filters=self._scoped({"id": step_id, "session_id": session_id})
        )
        return steps[0] if steps else None

    async def get_steps_by_plan(self, plan_id: str, session_id: Optional[str] = None) -> List[Step]:
        """Steps of a plan in creation order."""
        filters: Dict[str, Any] = {"plan_id": plan_id}
        if session_id:
            filters["session_id"] = session_id
        return await self._select(
            Step, DataType.STEP, filters=self._scoped(filters), order_by="timestamp", descending=False
        )

    async def update_step(self, step: Step) -> None:
        step.revision += 1
        await self._update_item(step)

    # ========================================================================
    # Message Management
    # ========================================================================

    async def add_message(self, message: AgentMessage) -> None:
        await self._add_item(message)

    async def _verified_legacy_result(self, message: AgentMessage, step: Step) -> bool:
        """Accept only a matching pre-marker result from the same historical container."""
        if (
            step.status != StepStatus.COMPLETED
            or step.result_message_id is not None
            or not step.agent_reply
            or step.agent_reply != message.content
            or message.source != step.agent.value
        ):
            return False
        container = self._legacy_container_name or self._target_container_name
        filters = {"session_id": message.session_id, "plan_id": message.plan_id, "user_id": message.user_id}
        legacy_messages = await self._query_documents(
            container, DataType.MESSAGE.value, {**filters, "id": message.id}, None, False, 0, None
        )
        if self._legacy_container_name:
            legacy_messages = await self._without_state_copies(legacy_messages, set())
        legacy_steps = await self._query_documents(
            container, DataType.STEP.value, {**filters, "id": step.id}, None, False, 0, None
        )
        if len(legacy_messages) != 1 or len(legacy_steps) != 1:
            return False
        historical_step = legacy_steps[0]
        historical_message = legacy_messages[0]
        return bool(
            "result_message_id" not in historical_step
            and "revision" not in historical_step
            and historical_step.get("status") == StepStatus.COMPLETED.value
            and historical_step.get("agent_reply") == message.content
            and historical_step.get("agent") == message.source
            and historical_message.get("step_id") == step.id
            and historical_message.get("message_type") == "action_response"
            and historical_message.get("source") == message.source
            and historical_message.get("content") == message.content
        )

    async def _committed_messages(self, messages: List[AgentMessage]) -> List[AgentMessage]:
        """Only expose the exact result atomically named by a completed step."""
        groups = {
            (message.plan_id, message.session_id)
            for message in messages
            if message.message_type == "action_response" and message.step_id
        }
        steps: Dict[Tuple[str, str, str], Step] = {}
        for plan_id, session_id in groups:
            for step in await self.get_steps_by_plan(plan_id, session_id):
                steps[(plan_id, session_id, step.id)] = step
        visible = []
        for message in messages:
            if message.message_type != "action_response":
                visible.append(message)
                continue
            step = steps.get((message.plan_id, message.session_id, message.step_id or ""))
            if (
                step is not None
                and step.user_id == message.user_id
                and step.status == StepStatus.COMPLETED
                and step.result_message_id == message.id
            ):
                visible.append(message)
            elif step is not None and step.user_id == message.user_id and await self._verified_legacy_result(message, step):
                visible.append(message)
        return visible

    async def get_messages_by_session(self, session_id: str, limit: Optional[int] = None) -> List[AgentMessage]:
        """Messages of a session in chronological order (``limit`` of ``0``/``None`` means unlimited)."""
        _, count = _validate_window(0, limit or None)
        messages = await self._select(
            AgentMessage,
            DataType.MESSAGE,
            filters=self._scoped({"session_id": session_id}),
            order_by="timestamp",
            descending=False,
        )
        visible = await self._committed_messages(messages)
        return visible[:count] if count is not None else visible

    async def get_messages_by_plan(self, plan_id: str) -> List[AgentMessage]:
        messages = await self._select(
            AgentMessage,
            DataType.MESSAGE,
            filters=self._scoped({"plan_id": plan_id}),
            order_by="timestamp",
            descending=False,
        )
        return await self._committed_messages(messages)

    async def get_messages(
        self,
        session_id: str,
        plan_id: Optional[str] = None,
        step_id: Optional[str] = None,
    ) -> List[AgentMessage]:
        """Messages of a session with optional plan / step filters, chronological."""
        filters: Dict[str, Any] = {"session_id": session_id}
        if plan_id:
            filters["plan_id"] = plan_id
        if step_id:
            filters["step_id"] = step_id
        messages = await self._select(
            AgentMessage,
            DataType.MESSAGE,
            filters=self._scoped(filters),
            order_by="timestamp",
            descending=False,
        )
        return await self._committed_messages(messages)

    # ========================================================================
    # User history
    # ========================================================================

    async def get_user_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        """The user's most recent plans with objective, status and step count (newest first).

        Returns ``[]`` when this repository was created without a ``user_id``.
        """
        if not self.user_id:
            logger.warning("Cannot retrieve user history without user_id")
            return []

        plans = await self.get_all_plans(user_id=self.user_id, limit=limit)
        history = []
        for plan in plans:
            steps = await self.get_steps_by_plan(plan_id=plan.id, session_id=plan.session_id)
            history.append(
                {
                    "session_id": plan.session_id,
                    "plan_id": plan.id,
                    "objective": plan.initial_goal,  # Plan uses 'initial_goal' not 'objective'
                    "status": plan.overall_status,
                    "created_at": plan.timestamp,
                    "steps_count": len(steps),
                    "user_id": plan.user_id,
                }
            )
        return history

    # ========================================================================
    # Cleanup
    # ========================================================================

    async def delete_plan_and_related(self, plan_id: str, session_id: str) -> None:
        """Delete a plan and its steps and messages from the STATE container only (rule L-5)."""
        await self.ensure_initialized()
        items = await self._store.query(
            self._target_container_name,
            "SELECT c.id FROM c WHERE c.session_id=@session_id AND (c.plan_id=@plan_id OR c.id=@plan_id)",
            [
                {"name": "@session_id", "value": session_id},
                {"name": "@plan_id", "value": plan_id},
            ],
            partition_key=session_id,
        )
        for item in items:
            await self._store.delete(self._target_container_name, item["id"], session_id)
        logger.info("Deleted plan %s and %d related items", plan_id, len(items))
