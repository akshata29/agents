"""P02-T03: Deep Research state repository - shared-store adapter, dual-read paging, delete scope.

UNIT-TEST DOUBLE NOTICE
-----------------------
Every test here runs against ``_FakeStore``, an in-memory stand-in for ``accelerator_common``'s
``CosmosStore``. It understands only the SQL shapes this repository emits and fails loudly on any other. These
tests therefore check the repository's own logic (query construction, windowing, the shadow rule, write and
delete targets, lifecycle, logging). They are NOT evidence about Azure Cosmos DB itself and they are NOT live or
gate evidence: no real account was read, and the location of any legacy Deep Research data is still an open
deployment decision (P02-T06).
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from app.models.file_models import FileMetadata, FileType, ProcessingStatus
from app.models.persistence_models import ResearchRun, ResearchSession, session_document_id
from app.persistence import PersistenceUnavailableError, ResearchRepository
from app.persistence import research_repository as repository_module

STATE_DB = "accelerator_state"
STATE = "deep_research_sessions"
LEGACY_DB = "legacy_db"
LEGACY = "legacy_sessions"
_BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


# ============================================================================
# Unit-test double: an in-memory Cosmos account and a CosmosStore stand-in
# ============================================================================

_EQUALS = re.compile(r"^c\.(\w+)=@(\w+)$")
_AT_LEAST = re.compile(r"^c\.(\w+)>=@min_(\w+)$")
_SELECT = re.compile(
    r"^SELECT (?P<columns>\*|c\.\w+(?:, c\.\w+)*) FROM c WHERE (?P<where>.+?)"
    r"(?: ORDER BY c\.(?P<order>\w+) (?P<direction>ASC|DESC))?"
    r"(?: OFFSET (?P<offset>\d+) LIMIT (?P<limit>\d+))?$"
)
_EXISTS = "SELECT c.id FROM c WHERE ARRAY_CONTAINS(@ids, c.id)"
_SESSION_ITEMS = "SELECT c.id FROM c WHERE c.session_id=@session_id"


class _Account:
    """Databases -> containers -> documents, an operation log and switches for injected failures."""

    def __init__(self) -> None:
        self.databases: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
            STATE_DB: {STATE: [], LEGACY: []},
            LEGACY_DB: {LEGACY: []},
        }
        self.ops: List[Tuple[Any, ...]] = []
        self.query_error: Optional[BaseException] = None
        self.open_error: Optional[BaseException] = None
        self.credential_kwargs: List[Dict[str, Any]] = []

    def seed(self, container: str, *documents: Dict[str, Any], database: Optional[str] = None) -> None:
        database = database or (STATE_DB if container == STATE else LEGACY_DB)
        self.databases[database][container].extend(copy.deepcopy(document) for document in documents)

    def docs(self, container: str, database: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.databases[database or (STATE_DB if container == STATE else LEGACY_DB)][container]

    def ops_of(self, kind: str, container: Optional[str] = None, database: Optional[str] = None) -> List[Tuple[Any, ...]]:
        return [
            op
            for op in self.ops
            if op[0] == kind
            and (container is None or (len(op) > 2 and op[2] == container))
            and (database is None or (len(op) > 1 and op[1] == database))
        ]


class _FakeStore:
    """The CosmosStore surface this repository may use: open/close/create/upsert/delete/query - nothing else."""

    account: _Account  # bound per test by the ``account`` fixture

    def __init__(self, endpoint: str, database: str, credential: Any, **_: Any) -> None:
        self._account = type(self).account
        self._database = database
        self._account.ops.append(("store_init", database, endpoint))

    async def open(self) -> None:
        await asyncio.sleep(0)  # yield, so that concurrent first uses really interleave
        if self._account.open_error is not None:
            raise self._account.open_error
        self._account.ops.append(("open", self._database))

    async def close(self) -> None:
        self._account.ops.append(("close", self._database))

    def _documents(self, container: str) -> List[Dict[str, Any]]:
        try:
            return self._account.databases[self._database][container]
        except KeyError:
            raise LookupError(
                f"{self._database}/{container} does not exist (the repository must never create one)"
            ) from None

    async def create(self, container: str, item: Dict[str, Any]) -> Dict[str, Any]:
        documents = self._documents(container)
        self._account.ops.append(("create", self._database, container, copy.deepcopy(item)))
        if any(document["id"] == item["id"] for document in documents):
            raise RuntimeError("Conflict: an item with this id already exists")
        documents.append(copy.deepcopy(item))
        return copy.deepcopy(item)

    async def upsert(self, container: str, item: Dict[str, Any]) -> Dict[str, Any]:
        documents = self._documents(container)
        self._account.ops.append(("upsert", self._database, container, copy.deepcopy(item)))
        for index, document in enumerate(documents):
            if document["id"] == item["id"]:
                documents[index] = copy.deepcopy(item)
                break
        else:
            documents.append(copy.deepcopy(item))
        return copy.deepcopy(item)

    async def delete(self, container: str, item_id: str, partition_key: Any) -> bool:
        documents = self._documents(container)
        self._account.ops.append(("delete", self._database, container, item_id, partition_key))
        remaining = [d for d in documents if not (d["id"] == item_id and d.get("session_id") == partition_key)]
        removed = len(remaining) != len(documents)
        documents[:] = remaining
        return removed

    async def query(
        self,
        container: str,
        query: str,
        parameters: Optional[Sequence[Dict[str, Any]]] = None,
        *,
        partition_key: Any = None,
    ) -> List[Dict[str, Any]]:
        documents = self._documents(container)
        params = {parameter["name"]: parameter["value"] for parameter in (parameters or [])}
        self._account.ops.append(("query", self._database, container, query, params, partition_key))
        if self._account.query_error is not None:
            raise self._account.query_error
        scope = documents if partition_key is None else [d for d in documents if d.get("session_id") == partition_key]
        return copy.deepcopy(self._evaluate(scope, query, params))

    @staticmethod
    def _evaluate(documents: List[Dict[str, Any]], query: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        if query == _EXISTS:
            wanted = set(params["@ids"])
            return [{"id": d["id"]} for d in documents if d["id"] in wanted]
        if query == _SESSION_ITEMS:
            return [{"id": d["id"]} for d in documents if d.get("session_id") == params["@session_id"]]
        match = _SELECT.match(query)
        if match is None:
            raise AssertionError(f"unsupported SQL shape reached the store: {query!r}")
        rows = list(documents)
        for clause in match["where"].split(" AND "):
            equals, at_least = _EQUALS.match(clause), _AT_LEAST.match(clause)
            if equals is not None:
                field, name = equals.groups()
                value = params[f"@{name}"]
                rows = [d for d in rows if field in d and d[field] == value]
            elif at_least is not None:
                field, name = at_least.groups()
                value = params[f"@min_{name}"]
                rows = [d for d in rows if d.get(field) is not None and d[field] >= value]
            else:
                raise AssertionError(f"unsupported WHERE clause reached the store: {clause!r}")
        if match["order"]:
            rows.sort(key=lambda d: d.get(match["order"]) or "", reverse=match["direction"] == "DESC")
        if match["limit"] is not None:
            start = int(match["offset"])
            rows = rows[start : start + int(match["limit"])]
        if match["columns"] != "*":
            columns = [column.strip()[2:] for column in match["columns"].split(",")]
            rows = [{column: d[column] for column in columns if column in d} for d in rows]
        return rows


@pytest.fixture()
def account(monkeypatch: pytest.MonkeyPatch) -> _Account:
    acct = _Account()

    class _BoundStore(_FakeStore):
        account = acct

    class _Credential:
        async def close(self) -> None:
            acct.ops.append(("credential_close",))

    def _build_credential(**kwargs: Any) -> _Credential:
        acct.credential_kwargs.append(kwargs)
        return _Credential()

    monkeypatch.setattr(repository_module, "CosmosStore", _BoundStore)
    monkeypatch.setattr(repository_module, "build_async_credential", _build_credential)
    return acct


def make_repo(
    *,
    legacy_database: Optional[str] = LEGACY_DB,
    legacy_container: Optional[str] = LEGACY,
    client_id: Optional[str] = None,
) -> ResearchRepository:
    return ResearchRepository(
        endpoint="https://cosmos.example",
        state_database=STATE_DB,
        state_container=STATE,
        legacy_database=legacy_database,
        legacy_container=legacy_container,
        client_id=client_id,
    )


def make_state_only_repo() -> ResearchRepository:
    return make_repo(legacy_database=None, legacy_container=None)


# ============================================================================
# Document builders (shapes match what the models persist)
# ============================================================================


def ts(n: int) -> str:
    return (_BASE + timedelta(seconds=n)).isoformat(timespec="microseconds")


def session_doc(session: str, *, user: str = "u1", t: int = 0) -> Dict[str, Any]:
    return {
        "id": session_document_id(session), "data_type": "session", "session_id": session, "user_id": user,
        "created_at": ts(t), "last_active": ts(t), "metadata": None,
    }


def run_doc(
    run: str, *, session: str = "s1", user: str = "u1", t: int = 0, topic: str = "topic",
    status: str = "completed", doc_id: Optional[str] = None, **extra: Any,
) -> Dict[str, Any]:
    return {
        "id": doc_id or f"doc-{run}", "data_type": "research_run", "run_id": run, "session_id": session,
        "user_id": user, "topic": topic, "status": status, "started_at": ts(t), **extra,
    }


def file_doc(
    file_id: str, *, session: str = "s1", user: str = "u1", t: int = 0, status: str = "completed"
) -> Dict[str, Any]:
    return {
        "id": file_id, "data_type": "document", "session_id": session, "user_id": user, "filename": f"{file_id}.pdf",
        "file_type": "pdf", "file_size": 10, "mime_type": "application/pdf",
        "file_path": f"https://blob.invalid/{file_id}", "processing_status": status, "upload_timestamp": ts(t),
    }


def run_ids(models: Sequence[Any]) -> List[str]:
    return [model.run_id for model in models]


# ============================================================================
# Lifecycle
# ============================================================================


@pytest.mark.asyncio
async def test_initialize_opens_only_the_state_database_when_no_legacy_is_configured(account: _Account) -> None:
    repo = make_state_only_repo()
    assert repo.legacy_enabled is False
    await repo.initialize()
    await repo.initialize()  # idempotent
    assert [op[:2] for op in account.ops_of("store_init")] == [("store_init", STATE_DB)]
    assert len(account.ops_of("open")) == 1


@pytest.mark.parametrize(
    "legacy_database,legacy_container,enabled",
    [
        (None, None, False),
        (LEGACY_DB, None, False),
        (None, LEGACY, False),
        ("", "", False),
        (STATE_DB, STATE, False),  # the legacy pair is the state pair: nothing to fall back to
        (STATE_DB, LEGACY, True),
        (LEGACY_DB, LEGACY, True),
        (LEGACY_DB, STATE, True),
    ],
)
def test_legacy_fallback_needs_both_names_and_a_location_different_from_the_state_pair(
    legacy_database: Optional[str], legacy_container: Optional[str], enabled: bool
) -> None:
    repo = make_repo(legacy_database=legacy_database, legacy_container=legacy_container)
    assert repo.legacy_enabled is enabled


@pytest.mark.asyncio
async def test_a_second_read_only_store_is_opened_only_when_the_legacy_database_differs(account: _Account) -> None:
    other = make_repo(legacy_database=LEGACY_DB)
    await other.initialize()
    assert [op[1] for op in account.ops_of("store_init")] == [STATE_DB, LEGACY_DB]
    await other.close()

    account.ops.clear()
    same = make_repo(legacy_database=STATE_DB)
    await same.initialize()
    assert [op[1] for op in account.ops_of("store_init")] == [STATE_DB]  # one store serves both containers
    await same.close()


@pytest.mark.asyncio
async def test_concurrent_first_use_opens_the_store_once(account: _Account) -> None:
    repo = make_state_only_repo()
    await asyncio.gather(repo.get_session("a"), repo.get_session("b"), repo.get_session("c"))
    assert len(account.ops_of("store_init")) == 1 and len(account.ops_of("open")) == 1


@pytest.mark.asyncio
async def test_failed_open_closes_what_was_opened_and_a_retry_can_succeed(account: _Account) -> None:
    repo = make_repo()
    account.open_error = RuntimeError("cosmos is down")
    with pytest.raises(RuntimeError, match="cosmos is down"):
        await repo.initialize()
    assert ("close", STATE_DB) in account.ops and ("credential_close",) in account.ops
    assert repo._state is None  # nothing half-initialised is left behind

    account.open_error = None
    account.ops.clear()
    assert await repo.get_session("s1") is None  # the retry opens a fresh store
    assert len(account.ops_of("open")) == 2  # state + legacy databases


@pytest.mark.asyncio
async def test_close_releases_the_stores_then_the_credential_and_the_repository_can_reopen(account: _Account) -> None:
    repo = make_repo()
    await repo.initialize()
    account.ops.clear()
    await repo.close()
    assert [op for op in account.ops] == [("close", LEGACY_DB), ("close", STATE_DB), ("credential_close",)]
    await repo.close()  # a second close is harmless
    assert len(account.ops) == 3
    assert await repo.get_session("s1") is None  # lazily reinitialised
    await repo.close()


@pytest.mark.asyncio
async def test_async_context_manager_opens_and_closes(account: _Account) -> None:
    async with make_state_only_repo() as repo:
        assert repo._state is not None
    assert account.ops_of("close") and ("credential_close",) in account.ops


@pytest.mark.asyncio
async def test_credential_comes_from_the_shared_keyless_builder(account: _Account) -> None:
    await make_repo(client_id="user-assigned-client").initialize()
    await make_repo().initialize()
    assert account.credential_kwargs == [{"client_id": "user-assigned-client"}, {"client_id": None}]


def test_constructor_validates_and_takes_no_secret_parameter() -> None:
    parameters = inspect.signature(ResearchRepository.__init__).parameters
    assert not [name for name in parameters if "key" in name.lower() or "secret" in name.lower()]
    assert {"endpoint", "state_database", "state_container", "legacy_database", "legacy_container"} <= set(parameters)
    for bad in (
        dict(endpoint="", state_database="d", state_container="c"),
        dict(endpoint="e", state_database="", state_container="c"),
        dict(endpoint="e", state_database="d", state_container=""),
    ):
        with pytest.raises(ValueError):
            ResearchRepository(**bad)


def test_persistence_unavailable_error_is_a_runtime_error() -> None:
    assert issubclass(PersistenceUnavailableError, RuntimeError)


def test_the_repository_never_creates_databases_or_containers() -> None:
    source = inspect.getsource(repository_module)
    for forbidden in ("create_container", "create_database", "if_not_exists"):
        assert forbidden not in source
    assert not [name for name in dir(ResearchRepository) if "checkpoint" in name.lower()]


# ============================================================================
# Writes go to the state container only
# ============================================================================


@pytest.mark.asyncio
async def test_writes_go_to_the_state_container_only_and_round_trip(account: _Account) -> None:
    repo = make_repo()
    session = ResearchSession(session_id="s1", user_id="u1")
    run = ResearchRun(run_id="r1", session_id="s1", user_id="u1", topic="demand for widgets")
    document = FileMetadata(
        id="f1", session_id="s1", user_id="u1", filename="10-K.pdf", file_type=FileType.PDF, file_size=10,
        mime_type="application/pdf", file_path="https://blob.invalid/f1",
    )

    await repo.create_session(session)
    await repo.create_run(run)
    await repo.create_document(document)
    document.processing_status = ProcessingStatus.COMPLETED
    await repo.save_document(document)
    await repo.update_run("r1", {"status": "completed", "completed_at": _BASE + timedelta(seconds=5)})
    await repo.touch_session("s1")

    writes = [op for op in account.ops if op[0] in {"create", "upsert"}]
    assert [op[0] for op in writes] == ["create", "create", "create", "upsert", "upsert", "upsert"]
    assert {op[1:3] for op in writes} == {(STATE_DB, STATE)}  # never the legacy location
    for op in writes:
        json.dumps(op[3])  # datetimes and enums were serialised to JSON values
    assert writes[0][3]["id"] == session.id and writes[0][3]["data_type"] == "session"
    assert writes[1][3]["data_type"] == "research_run" and writes[1][3]["started_at"].endswith("+00:00")
    assert writes[2][3]["data_type"] == "document" and writes[2][3]["file_type"] == "pdf"
    assert writes[2][3]["processing_status"] == "pending" and writes[3][3]["processing_status"] == "completed"
    assert account.ops_of("query", LEGACY, LEGACY_DB) != []  # the legacy copy is consulted for reads only
    assert account.docs(LEGACY) == []

    stored = await repo.get_run("r1")
    assert stored is not None and stored.status == "completed" and stored.completed_at is not None
    assert (await repo.get_document("f1")).processing_status == ProcessingStatus.COMPLETED


@pytest.mark.asyncio
async def test_create_is_create_only_so_an_existing_id_is_a_conflict_not_an_overwrite(account: _Account) -> None:
    repo = make_state_only_repo()
    session = ResearchSession(session_id="s1", user_id="u1")
    await repo.create_session(session)
    with pytest.raises(RuntimeError, match="Conflict"):
        await repo.create_session(ResearchSession(id=session.id, session_id="s1", user_id="attacker"))
    assert account.docs(STATE)[0]["user_id"] == "u1"


@pytest.mark.asyncio
async def test_ensure_session_creates_deterministically_and_never_replaces_an_existing_owner(
    account: _Account,
) -> None:
    repo = make_state_only_repo()
    created = await repo.ensure_session("s1", "u1")
    assert created.id == "session:s1" and created.user_id == "u1"
    assert len(account.ops_of("create")) == 1

    again = await repo.ensure_session("s1", "someone-else")
    assert again.user_id == "u1"  # the caller must compare owners; the stored owner is never replaced
    assert len(account.ops_of("create")) == 1

    with pytest.raises(ValueError):
        await repo.ensure_session("s2", "")


@pytest.mark.asyncio
async def test_ensure_session_conflict_rereads_the_winner(account: _Account, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_state_only_repo()
    account.seed(STATE, session_doc("s1", user="u2", t=1))  # created by a concurrent request in between
    original = repo.get_session
    calls = {"n": 0}

    async def racing_get(session_id: str) -> Optional[ResearchSession]:
        calls["n"] += 1
        return None if calls["n"] == 1 else await original(session_id)

    monkeypatch.setattr(repo, "get_session", racing_get)
    winner = await repo.ensure_session("s1", "u1")
    assert winner.user_id == "u2" and calls["n"] == 2

    async def failing_add(item: Any) -> None:
        raise RuntimeError("write failed")

    fresh = make_state_only_repo()
    monkeypatch.setattr(fresh, "_add_item", failing_add)
    with pytest.raises(RuntimeError, match="write failed"):
        await fresh.ensure_session("nobody", "u1")  # no concurrent winner: the real error surfaces


@pytest.mark.asyncio
async def test_updates_cannot_change_ownership_or_identity(account: _Account) -> None:
    repo = make_state_only_repo()
    account.seed(STATE, session_doc("s1", user="u1", t=1), run_doc("r1", user="u1", t=1))

    session = await repo.update_session(
        "s1",
        {"user_id": "attacker", "session_id": "other", "id": "x", "created_at": ts(99), "metadata": {"k": "v"}, "bogus": 1},
    )
    assert session is not None
    assert (session.user_id, session.session_id, session.id) == ("u1", "s1", "session:s1")
    assert session.created_at == datetime.fromisoformat(ts(1)) and session.metadata == {"k": "v"}
    assert "bogus" not in account.ops_of("upsert")[-1][3]

    run = await repo.update_run(
        "r1",
        {
            "status": "failed", "error_message": "Research failed (X)", "user_id": "attacker", "run_id": "z",
            "session_id": "other", "id": "x", "data_type": "nope", "started_at": ts(99), "bogus": 1,
        },
    )
    assert run is not None
    assert (run.user_id, run.run_id, run.session_id, run.id, run.data_type) == ("u1", "r1", "s1", "doc-r1", "research_run")
    assert run.started_at == datetime.fromisoformat(ts(1))
    assert run.status == "failed" and run.error_message == "Research failed (X)"
    assert "bogus" not in account.ops_of("upsert")[-1][3]


@pytest.mark.asyncio
async def test_updating_a_missing_session_or_run_writes_nothing(account: _Account) -> None:
    repo = make_repo()
    assert await repo.update_session("missing", {"metadata": {}}) is None
    assert await repo.touch_session("missing") is None
    assert await repo.update_run("missing", {"status": "failed"}) is None
    assert account.ops_of("upsert") == [] and account.ops_of("create") == []


@pytest.mark.asyncio
async def test_update_run_serialises_datetimes_as_utc_iso_strings(account: _Account) -> None:
    repo = make_state_only_repo()
    account.seed(STATE, run_doc("r1", t=1))
    await repo.update_run("r1", {"completed_at": _BASE + timedelta(seconds=9), "execution_time": 8.0, "progress": 100.0})
    stored = account.docs(STATE)[0]
    assert stored["completed_at"] == ts(9) and stored["execution_time"] == 8.0
    assert stored["started_at"] == ts(1)


# ============================================================================
# Reads (state only)
# ============================================================================


@pytest.mark.asyncio
async def test_reads_are_scoped_to_the_user_ordered_newest_first_and_limited(account: _Account) -> None:
    repo = make_state_only_repo()
    account.seed(
        STATE,
        session_doc("a", t=1), session_doc("b", t=3), session_doc("c", t=2), session_doc("x", user="u2", t=9),
        run_doc("r1", t=1, topic="alpha"), run_doc("r2", t=3, topic="alpha"), run_doc("r3", t=2, topic="beta"),
        run_doc("r4", user="u2", t=9, topic="alpha"), run_doc("r5", session="s2", t=5, topic="alpha"),
    )
    assert [s.session_id for s in await repo.get_all_sessions("u1")] == ["b", "c", "a"]
    assert [s.session_id for s in await repo.get_all_sessions("u1", limit=2)] == ["b", "c"]
    assert run_ids(await repo.get_runs_by_user("u1")) == ["r5", "r2", "r3", "r1"]
    assert run_ids(await repo.get_runs_by_user("u1", limit=1)) == ["r5"]
    assert run_ids(await repo.get_runs_by_session("s1")) == ["r4", "r2", "r3", "r1"]  # a session read is not user-scoped
    assert run_ids(await repo.get_runs_by_topic("alpha", "u1")) == ["r5", "r2", "r1"]
    assert run_ids(await repo.get_runs_by_topic("alpha", "u2")) == ["r4"]
    assert (await repo.get_run("r3")).topic == "beta" and await repo.get_run("nope") is None
    assert (await repo.get_session("b")).user_id == "u1" and await repo.get_session("nope") is None


@pytest.mark.asyncio
async def test_a_user_id_is_mandatory_for_user_scoped_reads(account: _Account) -> None:
    repo = make_state_only_repo()
    for call in (
        repo.get_all_sessions(""),
        repo.get_runs_by_user(""),
        repo.get_runs_by_topic("topic", ""),
        repo.get_runs_by_topic("", "u1"),
        repo.get_recent_runs("", _BASE),
        repo.list_documents(""),
        repo.get_session(""),
        repo.get_run(""),
        repo.get_document(""),
    ):
        with pytest.raises(ValueError):
            await call
    assert account.ops == []  # rejected before any network activity


@pytest.mark.asyncio
async def test_get_recent_runs_uses_the_list_projection_and_the_range_filter(account: _Account) -> None:
    repo = make_state_only_repo()
    account.seed(
        STATE,
        run_doc("old", t=1, research_report="x" * 100), run_doc("mid", t=5, research_report="x" * 100),
        run_doc("new", t=9, research_report="x" * 100, completed_at=ts(10)), run_doc("other", user="u2", t=9),
        session_doc("s1", t=9),
    )
    rows = await repo.get_recent_runs("u1", _BASE + timedelta(seconds=5))
    assert [row["run_id"] for row in rows] == ["new", "mid"]
    assert set(rows[0]) == {"id", "run_id", "session_id", "user_id", "status", "topic", "started_at", "completed_at"}
    assert "research_report" not in rows[0] and "data_type" not in rows[0]  # the report is never fetched for a list
    query = account.ops_of("query", STATE)[-1]
    assert query[3].startswith("SELECT c.id, c.run_id, c.session_id, c.user_id, c.status, c.topic, c.started_at")
    assert query[4]["@min_started_at"] == ts(5) and query[4]["@user_id"] == "u1"
    assert (await repo.get_recent_runs("u1", _BASE + timedelta(seconds=5), limit=1))[0]["run_id"] == "new"


@pytest.mark.asyncio
async def test_document_reads_are_filtered_by_user_session_and_status(account: _Account) -> None:
    repo = make_state_only_repo()
    account.seed(
        STATE,
        file_doc("f1", t=1), file_doc("f2", t=3, session="s2"), file_doc("f3", t=2, status="failed"),
        file_doc("f4", user="u2", t=9), run_doc("r1", t=9), session_doc("s1", t=9),
    )
    assert [d.id for d in await repo.list_documents("u1")] == ["f2", "f3", "f1"]
    assert [d.id for d in await repo.list_documents("u1", session_id="s1")] == ["f3", "f1"]
    assert [d.id for d in await repo.list_documents("u1", processing_status="failed")] == ["f3"]
    assert [d.id for d in await repo.list_documents("u2")] == ["f4"]
    assert (await repo.get_document("f1")).file_type == FileType.PDF and await repo.get_document("nope") is None


# ============================================================================
# SQL safety, failure semantics and logging
# ============================================================================

_ALLOWED_SQL = (
    re.compile(
        r"^SELECT (\*|c\.\w+(, c\.\w+)*) FROM c WHERE c\.data_type=@data_type"
        r"( AND c\.\w+(=@\w+|>=@min_\w+))*( ORDER BY c\.\w+ (ASC|DESC))?( OFFSET \d+ LIMIT \d+)?$"
    ),
    re.compile(r"^SELECT c\.id FROM c WHERE ARRAY_CONTAINS\(@ids, c\.id\)$"),
    re.compile(r"^SELECT c\.id FROM c WHERE c\.session_id=@session_id$"),
)


@pytest.mark.asyncio
async def test_sql_text_comes_only_from_closed_vocabularies_and_values_are_bound(account: _Account) -> None:
    hostile = "x' OR 1=1 --"
    repo = make_repo()
    account.seed(STATE, session_doc("s1", t=1), run_doc("r1", t=1))
    await repo.get_session("s1")
    await repo.get_run("r1")
    await repo.get_all_sessions(hostile, limit=5)
    await repo.get_runs_by_user(hostile)
    await repo.get_runs_by_topic(hostile, hostile)
    await repo.get_runs_by_session(hostile)
    await repo.get_recent_runs(hostile, _BASE)
    await repo.list_documents(hostile, session_id=hostile, processing_status=hostile)
    await repo.get_document(hostile)
    await repo.delete_session(hostile)

    queries = account.ops_of("query")
    assert queries
    for op in queries:
        text, params = op[3], op[4]
        assert any(pattern.match(text) for pattern in _ALLOWED_SQL), text
        assert hostile not in text and "'" not in text and '"' not in text
        assert not re.search(r"@\w+", text) or all(name in params for name in re.findall(r"@\w+", text))
    assert any(hostile in op[4].values() for op in queries)  # ... and the hostile text travelled as a bound parameter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "build",
    [
        lambda q: q("checkpoint"),
        lambda q: q("unknown"),
        lambda q: q("session", {"session_id; DROP": 1}),
        lambda q: q("session", order_by="timestamp"),
        lambda q: q("research_run", min_values={"topic": "x"}),
        lambda q: q("research_run", projection="everything"),
    ],
    ids=["checkpoint-type", "unknown-type", "filter-field", "order-field", "range-field", "projection"],
)
async def test_invalid_query_definitions_are_rejected_before_any_network_activity(account: _Account, build: Any) -> None:
    repo = make_repo()
    with pytest.raises(ValueError):
        await repo._select_documents(build(repository_module._Query))
    for offset, limit in ((-1, 5), (0, -1)):
        with pytest.raises(ValueError):
            await repo._select_documents(repository_module._Query("session"), offset=offset, limit=limit)
    assert account.ops == []


@pytest.mark.asyncio
async def test_a_failing_query_raises_instead_of_reporting_no_results(account: _Account) -> None:
    repo = make_repo()
    account.query_error = RuntimeError("503 from Cosmos")
    for call in (repo.get_session("s1"), repo.get_runs_by_user("u1"), repo.list_documents("u1"), repo.get_recent_runs("u1", _BASE)):
        with pytest.raises(RuntimeError, match="503 from Cosmos"):
            await call


@pytest.mark.asyncio
async def test_a_malformed_stored_document_is_skipped_and_only_the_count_is_logged(
    account: _Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    records: List[Tuple[str, Dict[str, Any]]] = []

    class _Recorder:
        def __getattr__(self, level: str):
            return lambda event, **fields: records.append((event, fields))

    monkeypatch.setattr(repository_module, "logger", _Recorder())
    account.seed(
        STATE,
        run_doc("good", t=2, topic="a secret topic"),
        {**run_doc("bad", t=1, topic="another secret topic"), "started_at": "not-a-date"},
    )
    runs = await make_state_only_repo().get_runs_by_user("u1")
    assert run_ids(runs) == ["good"]
    assert ("research_repository.invalid_documents_skipped", {"data_type": "research_run", "count": 1}) in records


@pytest.mark.asyncio
async def test_logs_never_carry_query_text_topics_user_ids_or_filenames(
    account: _Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    records: List[Tuple[str, Dict[str, Any]]] = []

    class _Recorder:
        def __getattr__(self, level: str):
            return lambda event, **fields: records.append((event, fields))

    monkeypatch.setattr(repository_module, "logger", _Recorder())
    secret_topic, secret_user = "confidential merger topic", "user-oid-secret"
    account.seed(
        STATE,
        run_doc("r1", t=1, topic=secret_topic, user=secret_user, session="s-secret"),
        file_doc("secret-file", user=secret_user, session="s-secret"),
        {**run_doc("bad", t=2, user=secret_user), "started_at": "not-a-date"},
    )
    repo = make_repo()
    await repo.initialize()
    await repo.get_runs_by_topic(secret_topic, secret_user)
    await repo.get_runs_by_user(secret_user)
    await repo.list_documents(secret_user)
    await repo.delete_session("s-secret")
    assert records
    flat = json.dumps(records, default=str)
    for secret in (secret_topic, secret_user, "s-secret", "secret-file", "SELECT", "c.user_id"):
        assert secret not in flat


# ============================================================================
# Legacy location: read-only, never written, deleted or created
# ============================================================================


@pytest.mark.asyncio
async def test_legacy_is_only_ever_queried_never_written_deleted_or_created(account: _Account) -> None:
    account.seed(STATE, session_doc("s1", t=3), run_doc("r1", t=3))
    account.seed(LEGACY, session_doc("s0", t=1), run_doc("r0", t=1, session="s0"), run_doc("r00", t=2, session="s0"))
    legacy_before = copy.deepcopy(account.docs(LEGACY))
    layout_before = {db: sorted(containers) for db, containers in account.databases.items()}
    repo = make_repo()

    await repo.get_session("s0")
    await repo.get_all_sessions("u1")
    await repo.get_run("r0")
    await repo.get_runs_by_user("u1")
    await repo.get_runs_by_session("s0")
    await repo.get_runs_by_topic("topic", "u1")
    await repo.get_recent_runs("u1", _BASE)
    await repo.ensure_session("s9", "u1")
    await repo.create_run(ResearchRun(run_id="r9", session_id="s9", user_id="u1", topic="t"))
    await repo.update_run("r0", {"status": "failed"})  # a legacy document: the update lands in the state container
    await repo.update_session("s0", {"metadata": {"k": "v"}})
    await repo.delete_session("s0")
    await repo.delete_session("s1")

    legacy_ops = [op for op in account.ops if len(op) > 2 and op[1] == LEGACY_DB and op[2] == LEGACY]
    assert legacy_ops and {op[0] for op in legacy_ops} == {"query"}
    assert all(_ALLOWED_SQL[0].match(op[3]) for op in legacy_ops)  # plain typed SELECTs; no id-existence probes
    assert account.docs(LEGACY) == legacy_before
    assert {db: sorted(containers) for db, containers in account.databases.items()} == layout_before


@pytest.mark.asyncio
async def test_the_same_database_legacy_container_is_equally_read_only(account: _Account) -> None:
    account.seed(LEGACY, run_doc("old", t=1), database=STATE_DB)
    repo = make_repo(legacy_database=STATE_DB)
    assert run_ids(await repo.get_runs_by_user("u1")) == ["old"]
    await repo.update_run("old", {"status": "failed"})
    assert account.ops_of("upsert", LEGACY, STATE_DB) == [] and len(account.ops_of("upsert", STATE, STATE_DB)) == 1
    assert account.docs(LEGACY, STATE_DB)[0]["status"] == "completed"
    assert (await repo.get_run("old")).status == "failed"


@pytest.mark.asyncio
async def test_legacy_checkpoints_and_untyped_documents_are_never_returned(account: _Account) -> None:
    account.seed(
        LEGACY,
        {"id": "ck1", "data_type": "checkpoint", "session_id": "s1", "user_id": "u1", "run_id": "r1", "started_at": ts(1)},
        {"id": "raw", "session_id": "s1", "user_id": "u1", "run_id": "r2", "topic": "t", "started_at": ts(2)},
    )
    repo = make_repo()
    assert await repo.get_runs_by_user("u1") == []
    assert await repo.get_run("r1") is None and await repo.get_session("s1") is None
    assert await repo.get_recent_runs("u1", _BASE) == []


@pytest.mark.asyncio
async def test_documents_never_fall_back_to_the_legacy_location(account: _Account) -> None:
    account.seed(LEGACY, file_doc("legacy-file", t=1))
    repo = make_repo()
    assert await repo.get_document("legacy-file") is None
    assert await repo.list_documents("u1") == []
    assert account.ops_of("query", LEGACY, LEGACY_DB) == []  # not even queried


@pytest.mark.asyncio
async def test_without_a_legacy_location_only_the_state_container_is_ever_queried(account: _Account) -> None:
    account.seed(LEGACY, run_doc("old", t=1))
    repo = make_state_only_repo()
    assert await repo.get_runs_by_user("u1") == []
    assert {op[2] for op in account.ops_of("query")} == {STATE}


@pytest.mark.asyncio
async def test_state_copy_wins_over_the_legacy_copy_with_the_same_id(account: _Account) -> None:
    account.seed(STATE, run_doc("r1", t=5, doc_id="same", status="completed", topic="state copy"))
    account.seed(
        LEGACY,
        run_doc("r1", t=1, doc_id="same", status="running", topic="legacy copy"),
        run_doc("r2", t=2, doc_id="legacy-only"),
    )
    repo = make_repo()
    runs = await repo.get_runs_by_user("u1", limit=10)
    assert run_ids(runs) == ["r1", "r2"] and runs[0].topic == "state copy" and runs[0].status == "completed"
    assert (await repo.get_run("r1")).topic == "state copy"


@pytest.mark.asyncio
async def test_state_copy_hides_its_legacy_copy_even_when_it_would_not_match_the_filter(account: _Account) -> None:
    account.seed(STATE, run_doc("r1", user="u2", t=5, doc_id="same"))  # the authoritative copy belongs to another user
    account.seed(LEGACY, run_doc("r1", user="u1", t=5, doc_id="same"), run_doc("r2", user="u1", t=4))
    mine = await make_repo().get_runs_by_user("u1", limit=10)
    assert run_ids(mine) == ["r2"]


@pytest.mark.asyncio
async def test_updating_a_legacy_document_writes_a_state_copy_and_leaves_legacy_untouched(account: _Account) -> None:
    legacy_run = run_doc("r0", t=1, status="running")
    legacy_run["started_at"] = "2025-12-01T10:00:00"  # the old code wrote naive UTC timestamps
    legacy_session = {**session_doc("s0", t=1), "created_at": "2025-12-01T10:00:00", "last_active": "2025-12-01T10:00:00"}
    account.seed(LEGACY, legacy_run, legacy_session)
    before = copy.deepcopy(account.docs(LEGACY))
    repo = make_repo()

    run = await repo.update_run("r0", {"status": "failed"})
    session = await repo.update_session("s0", {"metadata": {"k": "v"}})
    assert run is not None and run.status == "failed" and run.started_at.tzinfo is not None
    assert run.started_at == datetime(2025, 12, 1, 10, 0, tzinfo=timezone.utc)  # naive legacy values are read as UTC
    assert session is not None and session.created_at.tzinfo is not None

    assert account.docs(LEGACY) == before
    assert {d["id"] for d in account.docs(STATE)} == {"doc-r0", "session:s0"}
    assert account.docs(STATE)[0]["started_at"] == "2025-12-01T10:00:00.000000+00:00"
    assert (await repo.get_run("r0")).status == "failed"  # the state copy now shadows the legacy one
    assert len(await repo.get_runs_by_user("u1")) == 1


@pytest.mark.asyncio
async def test_delete_session_removes_state_documents_only_and_a_legacy_copy_stays_readable(account: _Account) -> None:
    account.seed(
        STATE,
        session_doc("s1", t=1), run_doc("r1", t=1), run_doc("r2", t=2), file_doc("f1"),
        session_doc("s2", t=1), run_doc("r3", session="s2", t=1),
    )
    account.seed(LEGACY, run_doc("legacy-run", t=1, session="s1"))
    repo = make_repo()

    assert await repo.delete_session("s1") == 4
    assert {d["session_id"] for d in account.docs(STATE)} == {"s2"}
    deletes = account.ops_of("delete")
    assert len(deletes) == 4 and {op[1:3] for op in deletes} == {(STATE_DB, STATE)} and {op[4] for op in deletes} == {"s1"}
    assert account.ops_of("query", STATE, STATE_DB)[0][5] == "s1"  # the lookup is scoped to the partition
    assert run_ids(await repo.get_runs_by_session("s1")) == ["legacy-run"]  # documented limitation
    assert await repo.delete_session("s-empty") == 0
    with pytest.raises(ValueError):
        await repo.delete_session("")


@pytest.mark.asyncio
async def test_runs_by_topic_and_session_include_legacy_runs_newest_first(account: _Account) -> None:
    account.seed(STATE, run_doc("new", t=9, topic="t"), run_doc("other", t=8, topic="x"))
    account.seed(LEGACY, run_doc("old", t=1, topic="t"), run_doc("older", t=0, topic="t", user="u2"))
    repo = make_repo()
    assert run_ids(await repo.get_runs_by_topic("t", "u1")) == ["new", "old"]
    assert run_ids(await repo.get_runs_by_session("s1")) == ["new", "other", "old", "older"]
    assert [row["run_id"] for row in await repo.get_recent_runs("u1", _BASE)] == ["new", "other", "old"]


# ============================================================================
# Window arithmetic: the OFFSET/LIMIT window is applied exactly once over the union
# ============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("descending", [True, False])
async def test_offset_window_is_applied_once_over_the_merged_sources(account: _Account, descending: bool) -> None:
    account.seed(STATE, *[run_doc(f"s{i}", t=110 - 10 * i, doc_id=f"s{i}") for i in range(1, 5)])
    account.seed(LEGACY, *[run_doc(f"l{i}", t=105 - 10 * i, doc_id=f"l{i}") for i in range(1, 5)])
    repo = make_repo()
    union = ["s1", "l1", "s2", "l2", "s3", "l3", "s4", "l4"]  # newest first
    if not descending:
        union.reverse()

    async def page(offset: int, limit: int) -> List[str]:
        query = repository_module._Query(
            "research_run", {"user_id": "u1"}, order_by="started_at", descending=descending
        )
        return [d["id"] for d in await repo._select_documents(query, offset=offset, limit=limit)]

    assert await page(2, 3) == union[2:5]
    assert await page(0, 3) + await page(3, 3) + await page(6, 3) == union  # consecutive pages tile the union
    assert await page(0, 100) == union and await page(8, 3) == [] and await page(0, 0) == []
    unbounded = repository_module._Query("research_run", {"user_id": "u1"}, order_by="started_at", descending=descending)
    assert [d["id"] for d in await repo._select_documents(unbounded, offset=3)] == union[3:]


@pytest.mark.asyncio
async def test_limited_read_is_not_starved_by_legacy_rows_shadowed_by_state_copies(account: _Account) -> None:
    # State holds old copies a1..a5; legacy holds NEWER stale twins of them plus six genuinely legacy runs.
    account.seed(STATE, *[run_doc(f"a{i}", t=i, doc_id=f"a{i}") for i in range(1, 6)])
    account.seed(
        LEGACY,
        *[run_doc(f"a{i}", t=100 + i, doc_id=f"a{i}", topic="stale twin") for i in range(1, 6)],
        *[run_doc(f"b{i}", t=49 + i, doc_id=f"b{i}") for i in range(1, 7)],
    )
    runs = await make_repo().get_runs_by_user("u1", limit=8)
    assert run_ids(runs) == ["b6", "b5", "b4", "b3", "b2", "b1", "a5", "a4"]
    assert all(run.topic != "stale twin" for run in runs)


def _random_corpus(rng: random.Random) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    stamps = iter(rng.sample(range(1, 500), 499))  # every timestamp is unique: no cross-source tie ambiguity
    owners = ["u1", "u1", "u2"]
    state = [run_doc(f"s{i}", user=rng.choice(owners), t=next(stamps), doc_id=f"s{i}") for i in range(rng.randint(0, 12))]
    legacy = [run_doc(f"l{i}", user=rng.choice(owners), t=next(stamps), doc_id=f"l{i}") for i in range(rng.randint(0, 40))]
    for document in state:
        if rng.random() < 0.6:  # stale twin: same id, different timestamp, sometimes a different owner
            legacy.append(run_doc(document["run_id"], user=rng.choice(["u1", "u2"]), t=next(stamps), doc_id=document["id"]))
    rng.shuffle(legacy)  # container order must not matter
    return state, legacy


def _reference_ids(
    state_docs: Sequence[Dict[str, Any]],
    legacy_docs: Sequence[Dict[str, Any]],
    *,
    user: str,
    descending: bool,
    offset: int,
    limit: Optional[int],
) -> List[str]:
    """The specification: (state docs) UNION (legacy docs whose id is absent from state), filter, order, window once."""
    shadowed = {d["id"] for d in state_docs}
    visible = [d for d in state_docs if d["user_id"] == user]
    visible += [d for d in legacy_docs if d["id"] not in shadowed and d["user_id"] == user]
    visible.sort(key=lambda d: d["started_at"], reverse=descending)
    end = None if limit is None else offset + limit
    return [d["id"] for d in visible][offset:end]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "min_page,max_page,iterations",
    [(25, 500, 40), (2, 3, 30), (1, 1, 15)],
    ids=["default-pages", "tiny-pages", "single-row-pages"],
)
async def test_dual_read_matches_the_reference_model_for_random_corpora(
    account: _Account, monkeypatch: pytest.MonkeyPatch, min_page: int, max_page: int, iterations: int
) -> None:
    # Tiny page sizes force the multi-page loop and the chunked existence query on small corpora.
    monkeypatch.setattr(repository_module, "_MIN_LEGACY_PAGE", min_page)
    monkeypatch.setattr(repository_module, "_MAX_PAGE", max_page)
    rng = random.Random(20261217)
    repo = make_repo()
    checked = 0
    for _ in range(iterations):
        state_docs, legacy_docs = _random_corpus(rng)
        account.docs(STATE)[:] = copy.deepcopy(state_docs)
        account.docs(LEGACY)[:] = copy.deepcopy(legacy_docs)
        for descending in (True, False):
            for offset in (0, 1, 3, 7):
                for limit in (None, 1, 3, 8, 50):
                    query = repository_module._Query(
                        "research_run", {"user_id": "u1"}, order_by="started_at", descending=descending
                    )
                    got = [d["id"] for d in await repo._select_documents(query, offset=offset, limit=limit)]
                    want = _reference_ids(
                        state_docs, legacy_docs, user="u1", descending=descending, offset=offset, limit=limit
                    )
                    assert got == want, (descending, offset, limit)
                    checked += 1
    assert checked == iterations * 2 * 4 * 5
