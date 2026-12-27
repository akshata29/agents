"""Deep Research state repository - the domain facade over the shared accelerator Cosmos store.

This module replaces the former ``cosmos_memory.CosmosMemoryStore`` (P02-T03: retire the duplicated Cosmos
plumbing). The generic parts (async client lifecycle, the keyless-credential rule, create / upsert / read /
delete / query) live in ``accelerator_common.persistence.cosmos_store.CosmosStore``. What is left here is only
what is Deep Research specific:

* typed ``ResearchSession`` / ``ResearchRun`` / ``FileMetadata`` (document) reads and writes,
* ``user_id`` scoping for every list read, and
* an optional, temporary, read-only fallback to the legacy Cosmos location while old data is still in use.

Contract (each point is covered by ``tests/test_research_repository.py``)
-------------------------------------------------------------------------
* Only ``session`` / ``research_run`` / ``document`` documents are ever read. ``data_type`` is the closed set
  ``_DATA_TYPES``, which has no checkpoint member, so legacy checkpoints can never be loaded through this class.
* Every write and every delete goes to the *state* container (``state_database`` / ``state_container``, in the
  deployment ``accelerator_state`` / ``deep_research_sessions`` with partition key ``/session_id``). The legacy
  location is never written to, never deleted from and never created. Containers and databases are never created
  here at all: their lifecycle belongs to infrastructure.
* SQL text is assembled only from closed allow-lists of field names (``_FILTER_FIELDS``, ``_ORDER_FIELDS``,
  ``_RANGE_FIELDS``, ``_PROJECTIONS``); every value is a bound query parameter.
* A failing query raises. It is never reported as "no results".
* Query text, parameter values (topics, user ids, filenames) and document content are never logged.

Where the old data lives is a deployment decision that this code does not guess. The legacy fallback is enabled
only when *both* ``legacy_database`` and ``legacy_container`` are given and differ from the state pair; if the
legacy database differs from the state database a second read-only store is opened on the same endpoint with
the same keyless credential.

Dual-read semantics
-------------------
A document that exists in the state container always wins over a legacy document with the same ``id``, even when
the two copies would sort differently or the state copy would not match the filter. Reads are logically
``(state documents) UNION (legacy documents whose id is absent from the state container)``, ordered and then
windowed (``OFFSET``/``LIMIT``) *once*, over that union: the first ``offset + limit`` rows of the state container
are fetched, the legacy container is paged until ``offset + limit`` rows that are not shadowed by a state copy
have been kept, and the merge is sliced once. Updating a legacy document writes the updated copy (same ``id``) to
the state container, which then shadows the legacy copy.

Known limitations (recorded in the implementation record)
---------------------------------------------------------
* Deletes affect only the state container. A legacy copy of the same session/run stays visible through the
  read-only fallback until the legacy location is drained or retired. There are deliberately no tombstones and no
  legacy deletes.
* Rows that tie on the sort key are ordered by ``id`` across sources; their order *within* one source is whatever
  Cosmos returns.
* The legacy container is paged with ``OFFSET``, whose RU cost grows with depth. Legacy data is finite and frozen.
* Reads are cross-partition (an equality filter on ``session_id`` is routed to one partition by Cosmos itself).
* ``id`` / ``run_id`` are treated as globally unique (the application generates GUIDs).
* Read-modify-write updates are last-writer-wins (there is no etag check); runs are written at start and at
  completion by one background task.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type, TypeVar

import structlog
from pydantic import BaseModel, ValidationError

from accelerator_common.identity.credentials import build_async_credential
from accelerator_common.persistence.cosmos_store import CosmosStore

from ..models.file_models import FileMetadata
from ..models.persistence_models import (
    ResearchRun,
    ResearchSession,
    as_utc,
    session_document_id,
    utc_now,
)

logger = structlog.get_logger(__name__)

ModelT = TypeVar("ModelT", bound=BaseModel)


class PersistenceUnavailableError(RuntimeError):
    """Raised by a service that needs Cosmos persistence when it is not configured or failed to initialise.

    The message is a fixed, content-free string. Routers translate it into an honest ``503``.
    """


# Closed vocabularies. Identifiers that are interpolated into SQL come only from these sets.
_DATA_TYPE_SESSION = "session"
_DATA_TYPE_RUN = "research_run"
_DATA_TYPE_DOCUMENT = "document"
_DATA_TYPES = frozenset({_DATA_TYPE_SESSION, _DATA_TYPE_RUN, _DATA_TYPE_DOCUMENT})
# File metadata never lived in the legacy Cosmos location (the old code kept it on local disk).
_LEGACY_DATA_TYPES = frozenset({_DATA_TYPE_SESSION, _DATA_TYPE_RUN})
_FILTER_FIELDS = frozenset(
    {"id", "session_id", "user_id", "run_id", "topic", "status", "processing_status"}
)
_ORDER_FIELDS = frozenset({"created_at", "started_at", "upload_timestamp"})
_RANGE_FIELDS = frozenset({"started_at"})
# Closed projections; every projection must carry ``id`` (shadow removal) and the order field (merge sort).
_PROJECTIONS: Dict[str, Tuple[str, ...]] = {
    "run_list": ("id", "run_id", "session_id", "user_id", "status", "topic", "started_at", "completed_at"),
}

# Fields a caller may never change through ``update_*`` (ownership and identity are immutable).
_IMMUTABLE_SESSION_FIELDS = frozenset({"id", "data_type", "session_id", "user_id", "created_at"})
_IMMUTABLE_RUN_FIELDS = frozenset({"id", "data_type", "run_id", "session_id", "user_id", "started_at"})

# Legacy paging: page size is ``offset + limit`` bounded to this range.
_MIN_LEGACY_PAGE = 25
_MAX_PAGE = 500


def _serialize_datetime(value: datetime) -> str:
    """One uniform ISO-8601 UTC representation (always with microseconds) so that string order == time order."""
    return as_utc(value).isoformat(timespec="microseconds")


def _json_safe(value: Any) -> Any:
    """Recursively convert datetimes to ISO-8601 strings and enums to their values (Cosmos stores JSON)."""
    if isinstance(value, datetime):
        return _serialize_datetime(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return value


def _to_document(model: BaseModel) -> Dict[str, Any]:
    return _json_safe(model.model_dump())


@dataclass(frozen=True)
class _Source:
    """One readable Cosmos location: a store (database) and a container name."""

    store: Any
    container: str


@dataclass(frozen=True)
class _Query:
    """A validated-before-use description of one typed read."""

    data_type: str
    filters: Mapping[str, Any] = field(default_factory=dict)
    order_by: Optional[str] = None
    descending: bool = False
    min_values: Mapping[str, Any] = field(default_factory=dict)
    projection: Optional[str] = None


def _validate_query(query: _Query) -> None:
    if query.data_type not in _DATA_TYPES:
        raise ValueError(
            f"Unsupported data_type {query.data_type!r}: only {sorted(_DATA_TYPES)} documents are readable"
        )
    unknown = sorted(set(query.filters) - _FILTER_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported filter field(s) {unknown}: expected a subset of {sorted(_FILTER_FIELDS)}")
    if query.order_by is not None and query.order_by not in _ORDER_FIELDS:
        raise ValueError(f"Unsupported order field {query.order_by!r}: expected one of {sorted(_ORDER_FIELDS)}")
    unknown = sorted(set(query.min_values) - _RANGE_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported range field(s) {unknown}: expected a subset of {sorted(_RANGE_FIELDS)}")
    if query.projection is not None:
        columns = _PROJECTIONS.get(query.projection)
        if columns is None:
            raise ValueError(f"Unsupported projection {query.projection!r}: expected one of {sorted(_PROJECTIONS)}")
        if "id" not in columns or (query.order_by is not None and query.order_by not in columns):
            raise ValueError("A projection must include 'id' and the order field")


def _validate_window(offset: Any, limit: Any) -> Tuple[int, Optional[int]]:
    start = int(offset)
    count = None if limit is None else int(limit)
    if start < 0 or (count is not None and count < 0):
        raise ValueError("offset and limit must be non-negative")
    return start, count


def _require(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is required")
    return value


def _sort_key(document: Mapping[str, Any], order_field: str) -> Tuple[int, str, str]:
    """Sort key over raw documents: missing values first, then ISO-8601 strings (lexicographic == chronological)."""
    value = document.get(order_field)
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


class ResearchRepository:
    """Deep Research sessions, runs and document metadata on the shared accelerator Cosmos store.

    All writes go to ``state_database``/``state_container``. ``legacy_database``/``legacy_container`` (both or
    neither) name an optional read-only fallback for data written by the previous implementation.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        state_database: str,
        state_container: str,
        legacy_database: Optional[str] = None,
        legacy_container: Optional[str] = None,
        client_id: Optional[str] = None,
    ) -> None:
        if not endpoint or not state_database or not state_container:
            raise ValueError("endpoint, state_database and state_container are required")
        self.endpoint = endpoint
        self.state_database = state_database
        self.state_container = state_container
        self.client_id = client_id
        self._legacy_database = legacy_database or None
        self._legacy_container_name = legacy_container or None
        self._legacy_enabled = bool(
            self._legacy_database
            and self._legacy_container_name
            and (self._legacy_database, self._legacy_container_name) != (state_database, state_container)
        )
        self._credential: Any = None
        self._store: Optional[CosmosStore] = None
        self._legacy_store: Optional[CosmosStore] = None
        self._state: Optional[_Source] = None
        self._legacy: Optional[_Source] = None
        self._initialized = asyncio.Event()
        self._init_lock = asyncio.Lock()

    # ========================================================================
    # Lifecycle
    # ========================================================================

    @property
    def legacy_enabled(self) -> bool:
        """True when the read-only legacy fallback is configured."""
        return self._legacy_enabled

    async def initialize(self) -> None:
        """Open the shared Cosmos store(s). Containers are managed by infrastructure, never created here."""
        if self._initialized.is_set():
            return
        async with self._init_lock:
            if self._initialized.is_set():
                return
            credential = None
            store = None
            legacy_store = None
            try:
                credential = build_async_credential(client_id=self.client_id or None)
                store = CosmosStore(self.endpoint, self.state_database, credential)
                await store.open()
                state = _Source(store, self.state_container)
                legacy: Optional[_Source] = None
                if self._legacy_enabled:
                    if self._legacy_database != self.state_database:
                        legacy_store = CosmosStore(self.endpoint, self._legacy_database, credential)
                        await legacy_store.open()
                        legacy = _Source(legacy_store, self._legacy_container_name)
                    else:
                        legacy = _Source(store, self._legacy_container_name)
                self._credential, self._store, self._legacy_store = credential, store, legacy_store
                self._state, self._legacy = state, legacy
                logger.info(
                    "research_repository.initialized",
                    state_database=self.state_database,
                    state_container=self.state_container,
                    legacy_read_only_fallback=self._legacy_enabled,
                )
                self._initialized.set()
            except Exception:
                for opened in (legacy_store, store):
                    if opened is not None:
                        await opened.close()
                if credential is not None:
                    await credential.close()
                raise

    async def ensure_initialized(self) -> None:
        if not self._initialized.is_set():
            await self.initialize()

    async def close(self) -> None:
        """Close the Cosmos client(s) and then the credential."""
        store, self._store = self._store, None
        legacy_store, self._legacy_store = self._legacy_store, None
        credential, self._credential = self._credential, None
        try:
            for opened in (legacy_store, store):
                if opened is not None:
                    await opened.close()
        finally:
            try:
                if credential is not None:
                    await credential.close()
            finally:
                self._state = None
                self._legacy = None
                self._initialized.clear()

    async def __aenter__(self) -> "ResearchRepository":
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.close()

    # ========================================================================
    # Writes (state container only)
    # ========================================================================

    async def _add_item(self, item: BaseModel) -> None:
        await self.ensure_initialized()
        await self._state.store.create(self._state.container, _to_document(item))

    async def _update_item(self, item: BaseModel) -> None:
        await self.ensure_initialized()
        await self._state.store.upsert(self._state.container, _to_document(item))

    # ========================================================================
    # Reads
    # ========================================================================

    @staticmethod
    def _build_query(
        query: _Query, offset: int, limit: Optional[int]
    ) -> Tuple[str, List[Dict[str, Any]]]:
        columns = "*" if query.projection is None else ", ".join(f"c.{name}" for name in _PROJECTIONS[query.projection])
        clauses = ["c.data_type=@data_type"]
        parameters: List[Dict[str, Any]] = [{"name": "@data_type", "value": query.data_type}]
        for name, value in query.filters.items():
            clauses.append(f"c.{name}=@{name}")
            parameters.append({"name": f"@{name}", "value": value})
        for name, value in query.min_values.items():
            clauses.append(f"c.{name}>=@min_{name}")
            parameters.append({"name": f"@min_{name}", "value": value})
        text = f"SELECT {columns} FROM c WHERE " + " AND ".join(clauses)
        if query.order_by is not None:
            text += f" ORDER BY c.{query.order_by} {'DESC' if query.descending else 'ASC'}"
        if limit is not None:
            # offset/limit were coerced to non-negative ints by _validate_window.
            text += f" OFFSET {offset} LIMIT {limit}"
        return text, parameters

    async def _query_documents(
        self, source: _Source, query: _Query, offset: int, limit: Optional[int]
    ) -> List[Dict[str, Any]]:
        """Run one windowed query against one source. Without a limit the offset is applied locally."""
        text, parameters = self._build_query(query, offset, limit)
        documents = await source.store.query(source.container, text, parameters)
        if limit is None and offset:
            return documents[offset:]
        return documents

    async def _without_state_copies(
        self, documents: Sequence[Dict[str, Any]], known_ids: set
    ) -> List[Dict[str, Any]]:
        """Drop legacy documents shadowed by a document with the same id in the state container.

        ``known_ids`` are ids already known to exist there (the state documents just fetched), so only the
        remaining ids need an existence query. The query is by id only and returns only ids, so it cannot
        expose a state document that the caller's filter would exclude.
        """
        candidates = [document for document in documents if document.get("id") not in known_ids]
        ids = [document.get("id") for document in candidates]
        present: set = set()
        for start in range(0, len(ids), _MAX_PAGE):
            rows = await self._state.store.query(
                self._state.container,
                "SELECT c.id FROM c WHERE ARRAY_CONTAINS(@ids, c.id)",
                [{"name": "@ids", "value": ids[start : start + _MAX_PAGE]}],
            )
            present.update(row.get("id") for row in rows)
        return [document for document in candidates if document.get("id") not in present]

    async def _select_dual(self, query: _Query, offset: int, limit: Optional[int]) -> List[Dict[str, Any]]:
        """State container first, read-only legacy fallback second, ordered and windowed exactly once."""
        state, legacy = self._state, self._legacy
        order_by, descending = query.order_by, query.descending

        if limit is None:
            primary = await self._query_documents(state, query, 0, None)
            fallback = await self._query_documents(legacy, query, 0, None)
            fallback = await self._without_state_copies(fallback, {document.get("id") for document in primary})
            return _merge_documents(primary, fallback, order_by, descending)[offset:]

        wanted = offset + limit
        if wanted == 0:
            return []

        # The first ``wanted`` merged rows can only come from the first ``wanted`` rows of each source.
        primary = await self._query_documents(state, query, 0, wanted)
        known_ids = {document.get("id") for document in primary}
        page_size = min(max(wanted, _MIN_LEGACY_PAGE), _MAX_PAGE)
        kept: List[Dict[str, Any]] = []
        position = 0
        while len(kept) < wanted:
            page = await self._query_documents(legacy, query, position, page_size)
            if not page:
                break
            visible = await self._without_state_copies(page, known_ids)
            kept.extend(visible[: wanted - len(kept)])
            if len(page) < page_size:
                break
            position += page_size
        return _merge_documents(primary, kept, order_by, descending)[offset : offset + limit]

    async def _select_documents(
        self, query: _Query, *, offset: int = 0, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Raw typed read with state-first / legacy-fallback semantics and one window."""
        # Validate everything that is interpolated into SQL before any network activity.
        _validate_query(query)
        start, count = _validate_window(offset, limit)
        await self.ensure_initialized()
        if self._legacy is None or query.data_type not in _LEGACY_DATA_TYPES:
            return await self._query_documents(self._state, query, start, count)
        return await self._select_dual(query, start, count)

    async def _select_models(
        self, model_class: Type[ModelT], query: _Query, *, offset: int = 0, limit: Optional[int] = None
    ) -> List[ModelT]:
        documents = await self._select_documents(query, offset=offset, limit=limit)
        models: List[ModelT] = []
        skipped = 0
        for document in documents:
            try:
                models.append(model_class.model_validate(document))
            except ValidationError:
                skipped += 1
        if skipped:
            # A single malformed stored document must not take the whole page down; only the count is logged.
            logger.warning(
                "research_repository.invalid_documents_skipped", data_type=query.data_type, count=skipped
            )
        return models

    # ========================================================================
    # Session management
    # ========================================================================

    async def create_session(self, session: ResearchSession) -> ResearchSession:
        """Create a session (create-only: an existing session id is never silently replaced)."""
        await self._add_item(session)
        return session

    async def get_session(self, session_id: str) -> Optional[ResearchSession]:
        sessions = await self._select_models(
            ResearchSession,
            _Query(_DATA_TYPE_SESSION, {"session_id": _require(session_id, "session_id")}),
            limit=1,
        )
        return sessions[0] if sessions else None

    async def ensure_session(self, session_id: str, user_id: str) -> ResearchSession:
        """Return the session, creating it for ``user_id`` on first use.

        The caller must compare the returned session's ``user_id`` with the caller (the session may belong to
        someone else). The state document id is deterministic, so two concurrent first requests cannot create
        two session rows: the loser's create conflicts and the winner's row is re-read.
        """
        _require(user_id, "user_id")
        existing = await self.get_session(session_id)
        if existing is not None:
            return existing
        session = ResearchSession(
            id=session_document_id(session_id), session_id=session_id, user_id=user_id
        )
        try:
            await self._add_item(session)
        except Exception:
            existing = await self.get_session(session_id)
            if existing is None:
                raise
            return existing
        return session

    async def update_session(self, session_id: str, updates: Mapping[str, Any]) -> Optional[ResearchSession]:
        """Apply allowed field updates; the updated copy is written to the state container."""
        current = await self.get_session(session_id)
        if current is None:
            return None
        allowed = {
            key: value
            for key, value in updates.items()
            if key in ResearchSession.model_fields and key not in _IMMUTABLE_SESSION_FIELDS
        }
        updated = ResearchSession.model_validate({**current.model_dump(), **allowed})
        await self._update_item(updated)
        return updated

    async def touch_session(self, session_id: str) -> Optional[ResearchSession]:
        return await self.update_session(session_id, {"last_active": utc_now()})

    async def get_all_sessions(self, user_id: str, limit: int = 50) -> List[ResearchSession]:
        """Sessions of ``user_id``, most recent first."""
        return await self._select_models(
            ResearchSession,
            _Query(_DATA_TYPE_SESSION, {"user_id": _require(user_id, "user_id")}, order_by="created_at", descending=True),
            limit=limit,
        )

    async def delete_session(self, session_id: str) -> int:
        """Delete a session and its runs and document metadata from the STATE container only.

        A legacy copy of the same session stays visible through the read-only fallback (documented limitation).
        Returns the number of deleted documents.
        """
        _require(session_id, "session_id")
        await self.ensure_initialized()
        items = await self._state.store.query(
            self._state.container,
            "SELECT c.id FROM c WHERE c.session_id=@session_id",
            [{"name": "@session_id", "value": session_id}],
            partition_key=session_id,
        )
        for item in items:
            await self._state.store.delete(self._state.container, item["id"], session_id)
        logger.info("research_repository.session_deleted", deleted_documents=len(items))
        return len(items)

    # ========================================================================
    # Run management
    # ========================================================================

    async def create_run(self, run: ResearchRun) -> ResearchRun:
        await self._add_item(run)
        return run

    async def get_run(self, run_id: str) -> Optional[ResearchRun]:
        runs = await self._select_models(
            ResearchRun, _Query(_DATA_TYPE_RUN, {"run_id": _require(run_id, "run_id")}), limit=1
        )
        return runs[0] if runs else None

    async def update_run(self, run_id: str, updates: Mapping[str, Any]) -> Optional[ResearchRun]:
        """Apply allowed field updates; the updated copy is written to the state container."""
        current = await self.get_run(run_id)
        if current is None:
            return None
        allowed = {
            key: value
            for key, value in updates.items()
            if key in ResearchRun.model_fields and key not in _IMMUTABLE_RUN_FIELDS
        }
        updated = ResearchRun.model_validate({**current.model_dump(), **allowed})
        await self._update_item(updated)
        return updated

    async def get_runs_by_session(self, session_id: str) -> List[ResearchRun]:
        """Runs of a session, most recent first."""
        return await self._select_models(
            ResearchRun,
            _Query(_DATA_TYPE_RUN, {"session_id": _require(session_id, "session_id")}, order_by="started_at", descending=True),
        )

    async def get_runs_by_user(self, user_id: str, limit: int = 50) -> List[ResearchRun]:
        """Runs of ``user_id``, most recent first."""
        return await self._select_models(
            ResearchRun,
            _Query(_DATA_TYPE_RUN, {"user_id": _require(user_id, "user_id")}, order_by="started_at", descending=True),
            limit=limit,
        )

    async def get_runs_by_topic(self, topic: str, user_id: str, limit: int = 20) -> List[ResearchRun]:
        """Runs of ``user_id`` with exactly this topic, most recent first (the topic is a bound parameter)."""
        return await self._select_models(
            ResearchRun,
            _Query(
                _DATA_TYPE_RUN,
                {"topic": _require(topic, "topic"), "user_id": _require(user_id, "user_id")},
                order_by="started_at",
                descending=True,
            ),
            limit=limit,
        )

    async def get_recent_runs(self, user_id: str, since: datetime, limit: int = 50) -> List[Dict[str, Any]]:
        """Lightweight run rows (``run_list`` projection, no report) started at or after ``since``."""
        return await self._select_documents(
            _Query(
                _DATA_TYPE_RUN,
                {"user_id": _require(user_id, "user_id")},
                order_by="started_at",
                descending=True,
                min_values={"started_at": _serialize_datetime(since)},
                projection="run_list",
            ),
            limit=limit,
        )

    # ========================================================================
    # Document (uploaded file) metadata
    # ========================================================================

    async def create_document(self, metadata: FileMetadata) -> FileMetadata:
        await self._add_item(metadata)
        return metadata

    async def save_document(self, metadata: FileMetadata) -> FileMetadata:
        """Upsert the metadata document (status transitions, markdown path)."""
        await self._update_item(metadata)
        return metadata

    async def get_document(self, file_id: str) -> Optional[FileMetadata]:
        documents = await self._select_models(
            FileMetadata, _Query(_DATA_TYPE_DOCUMENT, {"id": _require(file_id, "file_id")}), limit=1
        )
        return documents[0] if documents else None

    async def list_documents(
        self, user_id: str, session_id: Optional[str] = None, processing_status: Optional[str] = None
    ) -> List[FileMetadata]:
        """Documents of ``user_id`` (optionally one session / one processing status), newest first."""
        filters: Dict[str, Any] = {"user_id": _require(user_id, "user_id")}
        if session_id:
            filters["session_id"] = session_id
        if processing_status:
            filters["processing_status"] = processing_status
        return await self._select_models(
            FileMetadata,
            _Query(_DATA_TYPE_DOCUMENT, filters, order_by="upload_timestamp", descending=True),
        )
