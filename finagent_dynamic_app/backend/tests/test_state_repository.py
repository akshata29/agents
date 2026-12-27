"""P02-T02: FinAgent state repository - shared-store adapter, dual-read paging, delete scope.

UNIT-TEST DOUBLE NOTICE
-----------------------
Every test here runs against ``_FakeStore``, an in-memory stand-in for ``accelerator_common``'s
``CosmosStore``. It understands only the few SQL shapes this repository emits and fails loudly on any
other. These tests therefore check the repository's own logic (query construction, windowing, the
shadow rule, write and delete targets, lifecycle). They are NOT evidence about Azure Cosmos DB itself and
they are NOT live or gate evidence: no real account was read, and the F-1 legacy-data baseline is still open.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import inspect
import json
import random
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.task_models import AgentMessage, AgentType, Plan, Session, Step
from app.persistence import FinAgentStateRepository
from app.persistence import finagent_state_repository as repository_module
from app.routers import orchestration as orch_router
from auth_test_utils import bearer_headers, configure_test_auth

STATE = "state"
LEGACY = "legacy"
_BASE = datetime(2026, 1, 1)


# ============================================================================
# Unit-test double: an in-memory Cosmos account and a CosmosStore stand-in
# ============================================================================

_EQUALS = re.compile(r"^c\.(\w+)=@(\w+)$")
_SELECT = re.compile(
    r"^SELECT \* FROM c WHERE (?P<where>.+?)"
    r"(?: ORDER BY c\.(?P<order>\w+) (?P<direction>ASC|DESC))?"
    r"(?: OFFSET (?P<offset>\d+) LIMIT (?P<limit>\d+))?$"
)
_EXISTS = "SELECT c.id FROM c WHERE ARRAY_CONTAINS(@ids, c.id)"
_SESSION_ITEMS = "SELECT c.id FROM c WHERE c.session_id=@session_id"
_PLAN_ITEMS = "SELECT c.id FROM c WHERE c.session_id=@session_id AND (c.plan_id=@plan_id OR c.id=@plan_id)"


class _Account:
    """Containers -> documents, an operation log, and switches for injected failures."""

    def __init__(self) -> None:
        self.containers: Dict[str, List[Dict[str, Any]]] = {STATE: [], LEGACY: []}
        self.ops: List[Tuple[Any, ...]] = []
        self.query_error: Optional[BaseException] = None
        self.open_error: Optional[BaseException] = None

    def seed(self, container: str, *documents: Dict[str, Any]) -> None:
        self.containers[container].extend(copy.deepcopy(document) for document in documents)

    def ids(self, container: str) -> List[str]:
        return [document["id"] for document in self.containers[container]]

    def ops_of(self, kind: str, container: Optional[str] = None) -> List[Tuple[Any, ...]]:
        return [op for op in self.ops if op[0] == kind and (container is None or op[1] == container)]


class _FakeStore:
    """The CosmosStore surface this repository may use: open/close/create/upsert/delete/query - nothing else."""

    account: _Account  # bound per test by the ``account`` fixture

    def __init__(self, endpoint: str, database: str, credential: Any, **_: Any) -> None:
        self._account = type(self).account
        self._account.ops.append(("store_init", endpoint, database))

    async def open(self) -> None:
        await asyncio.sleep(0)  # yield, so that concurrent first uses really interleave
        if self._account.open_error is not None:
            raise self._account.open_error
        self._account.ops.append(("open",))

    async def close(self) -> None:
        self._account.ops.append(("close",))

    def _documents(self, container: str) -> List[Dict[str, Any]]:
        if container not in self._account.containers:
            raise LookupError(f"container {container!r} does not exist (the repository must never create one)")
        return self._account.containers[container]

    async def create(self, container: str, item: Dict[str, Any]) -> Dict[str, Any]:
        documents = self._documents(container)
        self._account.ops.append(("create", container, copy.deepcopy(item)))
        if any(document["id"] == item["id"] for document in documents):
            raise RuntimeError("Conflict: an item with this id already exists")
        documents.append(copy.deepcopy(item))
        return copy.deepcopy(item)

    async def upsert(self, container: str, item: Dict[str, Any]) -> Dict[str, Any]:
        documents = self._documents(container)
        self._account.ops.append(("upsert", container, copy.deepcopy(item)))
        for index, document in enumerate(documents):
            if document["id"] == item["id"]:
                documents[index] = copy.deepcopy(item)
                break
        else:
            documents.append(copy.deepcopy(item))
        return copy.deepcopy(item)

    async def delete(self, container: str, item_id: str, partition_key: Any) -> bool:
        documents = self._documents(container)
        self._account.ops.append(("delete", container, item_id, partition_key))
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
        self._account.ops.append(("query", container, query, params, partition_key))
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
        if query == _PLAN_ITEMS:
            return [
                {"id": d["id"]}
                for d in documents
                if d.get("session_id") == params["@session_id"]
                and (d.get("plan_id") == params["@plan_id"] or d["id"] == params["@plan_id"])
            ]
        match = _SELECT.match(query)
        if match is None:
            raise AssertionError(f"unsupported SQL shape reached the store: {query!r}")
        rows = list(documents)
        for clause in match["where"].split(" AND "):
            equals = _EQUALS.match(clause)
            if equals is None:
                raise AssertionError(f"unsupported WHERE clause reached the store: {clause!r}")
            field, name = equals.groups()
            value = params[f"@{name}"]
            rows = [d for d in rows if field in d and d[field] == value]
        if match["order"]:
            rows.sort(key=lambda d: d[match["order"]], reverse=match["direction"] == "DESC")
        if match["limit"] is not None:
            start = int(match["offset"])
            rows = rows[start : start + int(match["limit"])]
        return rows


@pytest.fixture()
def account(monkeypatch: pytest.MonkeyPatch) -> _Account:
    acct = _Account()

    class _BoundStore(_FakeStore):
        account = acct

    class _Credential:
        async def close(self) -> None:
            acct.ops.append(("credential_close",))

    monkeypatch.setattr(repository_module, "CosmosStore", _BoundStore)
    monkeypatch.setattr(repository_module, "build_async_credential", lambda **_: _Credential())
    return acct


def make_repo(
    *, user_id: Optional[str] = None, state: Optional[str] = STATE, legacy: str = LEGACY
) -> FinAgentStateRepository:
    return FinAgentStateRepository(
        endpoint="https://cosmos.example",
        database_name="finagent",
        container_name=legacy,
        user_id=user_id,
        state_container_name=state,
    )


# ============================================================================
# Document builders (shapes match what the FinAgent models persist)
# ============================================================================


def ts(n: int) -> str:
    return (_BASE + timedelta(seconds=n)).isoformat()


def session_doc(doc_id: str, session: str, *, user: str = "u1", t: int = 0) -> Dict[str, Any]:
    return {
        "id": doc_id, "data_type": "session", "session_id": session, "user_id": user,
        "created_at": ts(t), "last_active": ts(t), "timestamp": ts(t),
    }


def plan_doc(doc_id: str, *, session: str = "s1", user: str = "u1", t: int = 0, goal: str = "goal") -> Dict[str, Any]:
    return {
        "id": doc_id, "data_type": "plan", "session_id": session, "user_id": user,
        "initial_goal": goal, "timestamp": ts(t),
    }


def step_doc(doc_id: str, plan: str, session: str = "s1", *, user: str = "u1", t: int = 0) -> Dict[str, Any]:
    return {
        "id": doc_id, "data_type": "step", "plan_id": plan, "session_id": session, "user_id": user,
        "action": "a", "agent": AgentType.PLANNER.value, "timestamp": ts(t),
    }


def message_doc(
    doc_id: str, session: str, plan: str, *, user: str = "u1", t: int = 0, step: Optional[str] = None
) -> Dict[str, Any]:
    return {
        "id": doc_id, "data_type": "message", "session_id": session, "user_id": user, "plan_id": plan,
        "step_id": step, "content": "c", "source": "Human", "timestamp": ts(t),
    }


def ids(models: Sequence[Any]) -> List[str]:
    return [model.id for model in models]


@pytest.mark.asyncio
async def test_partial_action_response_is_hidden_until_its_step_commits(account: _Account) -> None:
    """A failed/interrupted write cannot leak through any message-read surface."""
    step = step_doc("step", "plan")
    step["status"] = "executing"
    partial = message_doc("partial", "s1", "plan", step="step")
    partial["message_type"] = "action_response"
    progress = message_doc("progress", "s1", "plan", step="step")
    progress["message_type"] = "progress"
    account.seed(STATE, step, partial, progress)
    repo = make_repo()

    async def visible():
        return [
            ids(await repo.get_messages_by_plan("plan")),
            ids(await repo.get_messages_by_session("s1")),
            ids(await repo.get_messages("s1", "plan", "step")),
        ]

    assert await visible() == [["progress"], ["progress"], ["progress"]]
    account.containers[STATE][0]["status"] = "failed"
    assert await visible() == [["progress"], ["progress"], ["progress"]]
    account.containers[STATE][0].update(status="completed", result_message_id="other-attempt")
    assert await visible() == [["progress"], ["progress"], ["progress"]]
    account.containers[STATE][0]["result_message_id"] = "partial"
    assert await visible() == [["partial", "progress"]] * 3


@pytest.mark.asyncio
async def test_verified_legacy_results_remain_visible_without_exposing_modern_staged_results(account: _Account) -> None:
    legacy_step = step_doc("legacy-step", "plan")
    legacy_step.update(status="completed", agent_reply="committed legacy result")
    progress = message_doc("progress", "s1", "plan", step="legacy-step")
    progress["message_type"] = "progress"
    result = message_doc("legacy-result", "s1", "plan", step="legacy-step")
    result.update(message_type="action_response", source=AgentType.PLANNER.value, content="committed legacy result")
    account.seed(LEGACY, legacy_step, progress, result)
    staged = message_doc("staged", "s1", "plan", step="legacy-step")
    staged.update(message_type="action_response", source=AgentType.PLANNER.value, content="uncommitted")
    account.seed(STATE, staged)
    repo = make_repo()
    expected = {"progress", "legacy-result"}
    assert set(ids(await repo.get_messages_by_plan("plan"))) == expected
    assert set(ids(await repo.get_messages_by_session("s1"))) == expected
    assert set(ids(await repo.get_messages("s1", "plan", "legacy-step"))) == expected

    account.containers[LEGACY][0]["agent_reply"] = "different result"
    assert ids(await repo.get_messages_by_plan("plan")) == ["progress"]


@pytest.mark.asyncio
async def test_legacy_provenance_requires_matching_schema_and_no_state_shadow(account: _Account) -> None:
    step = step_doc("old", "plan")
    step.update(status="completed", agent_reply="old output")
    message = message_doc("result", "s1", "plan", step="old")
    message.update(message_type="action_response", source=AgentType.PLANNER.value, content="old output")
    account.seed(LEGACY, step, message)
    repo = make_repo()
    assert ids(await repo.get_messages_by_plan("plan")) == ["result"]
    shadow = dict(message, content="new uncommitted output")
    account.seed(STATE, shadow)
    assert ids(await repo.get_messages_by_plan("plan")) == []

    account.containers[STATE] = [step.copy(), message.copy()]
    single = make_repo(state=STATE, legacy=STATE)
    assert ids(await single.get_messages_by_plan("plan")) == ["result"]
    account.containers[STATE][0]["revision"] = 0
    assert ids(await single.get_messages_by_plan("plan")) == []


@pytest.mark.asyncio
async def test_plan_and_step_revisions_survive_repository_reload(account: _Account) -> None:
    account.seed(STATE, plan_doc("plan"), step_doc("step", "plan"))
    repo = make_repo()
    plan = await repo.get_plan("plan", "s1")
    step = await repo.get_step("step", "s1")
    assert plan is not None and step is not None
    await repo.update_plan(plan)
    await repo.update_step(step)
    await repo.update_step(step)
    reopened = make_repo()
    assert (await reopened.get_plan("plan", "s1")).revision == 1
    assert (await reopened.get_step("step", "s1")).revision == 2


# ============================================================================
# Writes go to the state container only
# ============================================================================


@pytest.mark.asyncio
async def test_writes_go_to_the_state_container_only_and_round_trip(account: _Account) -> None:
    repo = make_repo(user_id="u1")
    session = Session(session_id="s1", user_id="u1")
    plan = Plan(session_id="s1", user_id="u1", initial_goal="analyze MSFT")
    step = Step(plan_id=plan.id, session_id="s1", user_id="u1", action="a", agent=AgentType.PLANNER)
    message = AgentMessage(session_id="s1", user_id="u1", plan_id=plan.id, content="c", source="Human")

    await repo.create_session(session)
    await repo.add_plan(plan)
    await repo.add_step(step)
    await repo.add_message(message)
    plan.total_steps = 1
    await repo.update_plan(plan)
    await repo.update_step(step)
    await repo.update_session(session)

    writes = [op for op in account.ops if op[0] in {"create", "upsert"}]
    assert [op[0] for op in writes] == ["upsert", "create", "create", "create", "upsert", "upsert", "upsert"]
    assert {op[1] for op in writes} == {STATE}
    assert account.ops_of("query", LEGACY) == [] and account.containers[LEGACY] == []
    for _, _, document in writes:
        json.dumps(document)  # datetimes were serialized to ISO-8601 strings
        assert isinstance(document["timestamp"], str)
    assert writes[1][2]["data_type"] == "plan"

    stored = await repo.get_plan(plan.id)
    assert stored is not None and stored.id == plan.id and stored.total_steps == 1


@pytest.mark.asyncio
async def test_add_is_create_only_so_an_existing_id_is_a_conflict_not_an_overwrite(account: _Account) -> None:
    repo = make_repo(user_id="u1")
    plan = Plan(session_id="s1", user_id="u1", initial_goal="g")
    await repo.add_plan(plan)
    with pytest.raises(RuntimeError, match="Conflict"):
        await repo.add_plan(plan)


# ============================================================================
# Legacy container: read-only, never written, deleted or created
# ============================================================================


@pytest.mark.asyncio
async def test_legacy_container_is_only_ever_queried_never_written_deleted_or_created(account: _Account) -> None:
    account.seed(STATE, plan_doc("p1", t=3), step_doc("st1", "p1", t=3), session_doc("sess", "s1", t=3))
    account.seed(
        LEGACY,
        plan_doc("p0", t=1), step_doc("st0", "p0", t=1), message_doc("m0", "s1", "p0", t=1),
        session_doc("sess0", "s1", t=1),
    )
    legacy_before = copy.deepcopy(account.containers[LEGACY])
    repo = make_repo(user_id="u1")

    await repo.get_session("s1")
    await repo.get_all_sessions()
    await repo.get_plan("p1")
    await repo.get_plan_by_session("s1")
    await repo.get_all_plans("u1")
    await repo.get_step("st1", "s1")
    await repo.get_steps_by_plan("p1", "s1")
    await repo.get_messages_by_session("s1")
    await repo.get_messages_by_plan("p0")
    await repo.get_messages("s1", "p0")
    await repo.get_user_history()
    await repo.create_session(Session(session_id="s9", user_id="u1"))
    await repo.add_plan(Plan(session_id="s9", user_id="u1", initial_goal="g"))
    await repo.delete_plan_and_related("p1", "s1")
    with pytest.raises(repository_module.LegacySessionReadOnlyError):
        await repo.delete_session("s1")

    legacy_ops = [op for op in account.ops if len(op) > 1 and op[1] == LEGACY]
    assert legacy_ops and {op[0] for op in legacy_ops} == {"query"}
    assert all(
        op[2].startswith("SELECT * FROM c WHERE c.data_type=@data_type") or op[2] == _SESSION_ITEMS
        for op in legacy_ops
    )
    assert account.containers[LEGACY] == legacy_before
    assert set(account.containers) == {STATE, LEGACY}  # no container appeared


@pytest.mark.asyncio
async def test_legacy_checkpoints_and_untyped_documents_are_never_returned(account: _Account) -> None:
    account.seed(
        LEGACY,
        {"id": "ck1", "data_type": "checkpoint", "session_id": "s1", "user_id": "u1", "timestamp": ts(1)},
        {"id": "raw", "session_id": "s1", "user_id": "u1", "plan_id": "p1", "content": "x", "source": "Human",
         "timestamp": ts(2)},
    )
    repo = make_repo(user_id="u1")
    assert await repo.get_messages_by_session("s1") == []
    assert await repo.get_plan("ck1") is None

    fresh = make_repo(user_id="u1")
    account.ops.clear()
    with pytest.raises(ValueError, match="Unsupported data_type"):
        await fresh._select(AgentMessage, "checkpoint", filters={"session_id": "s1"})
    assert account.ops == []  # rejected before any network activity
    assert not [name for name in dir(FinAgentStateRepository) if "checkpoint" in name.lower()]


def test_cosmos_memory_module_is_retired() -> None:
    import app.persistence as persistence

    assert importlib.util.find_spec("app.persistence.cosmos_memory") is None
    assert not hasattr(persistence, "CosmosMemoryStore")
    assert persistence.FinAgentStateRepository is FinAgentStateRepository


def test_constructor_has_no_secret_parameter_and_keeps_the_state_container_parameter() -> None:
    parameters = inspect.signature(FinAgentStateRepository.__init__).parameters
    assert "client_secret" not in parameters
    assert not [name for name in parameters if "key" in name.lower() or "secret" in name.lower()]
    assert "state_container_name" in parameters


# ============================================================================
# Shadow rule: a state copy always wins over a legacy copy with the same id
# ============================================================================


@pytest.mark.asyncio
async def test_state_copy_wins_over_legacy_copy_with_the_same_id(account: _Account) -> None:
    account.seed(STATE, plan_doc("p1", t=5, goal="state copy"))
    account.seed(LEGACY, plan_doc("p1", t=1, goal="legacy copy"), plan_doc("p2", t=2, goal="legacy only"))
    plans = await make_repo(user_id="u1").get_all_plans("u1", limit=10)
    assert ids(plans) == ["p1", "p2"]
    assert plans[0].initial_goal == "state copy"


@pytest.mark.asyncio
async def test_stale_legacy_copy_never_leaks_into_an_ascending_read(account: _Account) -> None:
    account.seed(STATE, step_doc("x", "p1", t=10))
    account.seed(LEGACY, step_doc("x", "p1", t=1), step_doc("y", "p1", t=5))
    steps = await make_repo(user_id="u1").get_steps_by_plan("p1", "s1")
    assert ids(steps) == ["y", "x"]
    assert steps[1].timestamp == datetime.fromisoformat(ts(10))


@pytest.mark.asyncio
async def test_state_copy_hides_its_legacy_copy_even_when_it_would_not_match_the_filter(account: _Account) -> None:
    account.seed(STATE, plan_doc("p1", user="u2", t=5))  # the authoritative copy belongs to another user now
    account.seed(LEGACY, plan_doc("p1", user="u1", t=5), plan_doc("p2", user="u1", t=4))
    mine = await make_repo(user_id="u1").get_all_plans("u1", limit=10)
    assert ids(mine) == ["p2"]


# ============================================================================
# Paging regressions
# ============================================================================


def _previous_double_window(
    state_docs: Sequence[Dict[str, Any]], legacy_docs: Sequence[Dict[str, Any]], *, offset: int, limit: int
) -> List[str]:
    """Re-statement of the removed algorithm, kept ONLY to show that the fixtures below discriminate it.

    It applied OFFSET/LIMIT inside each source, merged (state copies winning) and applied the window again.
    """

    def newest_first(docs: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return sorted(docs, key=lambda d: d["timestamp"], reverse=True)

    shadowed = {d["id"] for d in state_docs}
    from_state = newest_first(state_docs)[offset : offset + limit]
    from_legacy = [d for d in newest_first(legacy_docs)[offset : offset + limit] if d["id"] not in shadowed]
    return [d["id"] for d in newest_first(from_state + from_legacy)[offset : offset + limit]]


@pytest.mark.asyncio
@pytest.mark.parametrize("descending", [True, False])
async def test_offset_window_is_applied_once_over_the_merged_sources(account: _Account, descending: bool) -> None:
    state_docs = [plan_doc("s1", t=100), plan_doc("s2", t=90), plan_doc("s3", t=80), plan_doc("s4", t=70)]
    legacy_docs = [plan_doc("l1", t=95), plan_doc("l2", t=85), plan_doc("l3", t=75), plan_doc("l4", t=65)]
    account.seed(STATE, *state_docs)
    account.seed(LEGACY, *legacy_docs)
    repo = make_repo(user_id="u1")
    union = ["s1", "l1", "s2", "l2", "s3", "l3", "s4", "l4"]
    if not descending:
        union.reverse()

    async def page(offset: int, limit: int) -> List[str]:
        return ids(
            await repo._select(
                Plan, "plan", filters={"user_id": "u1"}, order_by="timestamp", descending=descending,
                offset=offset, limit=limit,
            )
        )

    assert await page(2, 3) == union[2:5]
    # consecutive pages tile the union exactly: nothing skipped, nothing repeated
    assert await page(0, 3) + await page(3, 3) + await page(6, 3) == union
    assert await page(0, 100) == union
    assert await page(8, 3) == []
    if descending:
        # the old algorithm answered ['s4', 'l4'] for this page, i.e. skipped s2/l2/s3
        assert _previous_double_window(state_docs, legacy_docs, offset=2, limit=3) == ["s4", "l4"] != union[2:5]


@pytest.mark.asyncio
async def test_limited_read_is_not_starved_by_legacy_rows_shadowed_by_state_copies(account: _Account) -> None:
    # State holds old copies a1..a5; legacy holds NEWER stale twins of them plus six genuinely legacy plans.
    state_docs = [plan_doc(f"a{i}", t=i) for i in range(1, 6)]
    legacy_docs = [plan_doc(f"a{i}", t=100 + i, goal="stale twin") for i in range(1, 6)]
    legacy_docs += [plan_doc(f"b{i}", t=49 + i) for i in range(1, 7)]
    account.seed(STATE, *state_docs)
    account.seed(LEGACY, *legacy_docs)

    plans = await make_repo(user_id="u1").get_all_plans("u1", limit=8)  # public API, offset 0

    expected = ["b6", "b5", "b4", "b3", "b2", "b1", "a5", "a4"]
    assert ids(plans) == expected
    # the old per-source LIMIT let the shadowed twins use up legacy slots and returned older rows instead
    assert _previous_double_window(state_docs, legacy_docs, offset=0, limit=8) != expected


@pytest.mark.asyncio
async def test_limited_read_pages_through_a_legacy_container_full_of_shadowed_rows(account: _Account) -> None:
    account.seed(STATE, *[plan_doc(f"x{i}", t=1000 + i) for i in range(28)])
    account.seed(LEGACY, *[plan_doc(f"x{i}", t=i) for i in range(28)], plan_doc("y1", t=-1), plan_doc("y2", t=-2))
    # newest-first the legacy container starts with 28 shadowed rows; ``wanted`` (30) forces page size 30
    plans = await make_repo(user_id="u1").get_all_plans("u1", limit=30)
    assert len(plans) == 30
    assert ids(plans)[-2:] == ["y1", "y2"]
    assert len(set(ids(plans))) == 30


def _random_corpus(rng: random.Random) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    stamps = iter(rng.sample(range(1, 500), 499))  # every timestamp is unique: no cross-source tie ambiguity
    owners = ["u1", "u1", "u2"]
    state = [plan_doc(f"s{i}", user=rng.choice(owners), t=next(stamps)) for i in range(rng.randint(0, 12))]
    legacy = [plan_doc(f"l{i}", user=rng.choice(owners), t=next(stamps)) for i in range(rng.randint(0, 40))]
    for document in state:
        if rng.random() < 0.6:  # stale twin: same id, different timestamp, sometimes a different owner
            legacy.append(plan_doc(document["id"], user=rng.choice(["u1", "u2"]), t=next(stamps), goal="stale"))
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
    visible.sort(key=lambda d: d["timestamp"], reverse=descending)
    end = None if limit is None else offset + limit
    return [d["id"] for d in visible][offset:end]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "min_page,max_page,iterations",
    [(25, 500, 200), (2, 3, 120), (1, 1, 60)],
    ids=["default-pages", "tiny-pages", "single-row-pages"],
)
async def test_dual_read_matches_the_reference_model_for_random_corpora(
    account: _Account, monkeypatch: pytest.MonkeyPatch, min_page: int, max_page: int, iterations: int
) -> None:
    # Tiny page sizes force the multi-page loop and the chunked existence query on small corpora.
    monkeypatch.setattr(repository_module, "_MIN_LEGACY_PAGE", min_page)
    monkeypatch.setattr(repository_module, "_MAX_PAGE", max_page)
    rng = random.Random(20261217)
    checked = 0
    for _ in range(iterations):
        state_docs, legacy_docs = _random_corpus(rng)
        account.containers[STATE] = copy.deepcopy(state_docs)
        account.containers[LEGACY] = copy.deepcopy(legacy_docs)
        repo = make_repo(user_id="u1")
        for _ in range(4):
            descending = rng.random() < 0.5
            offset = rng.randint(0, 8)
            limit = rng.choice([None, 0, 1, 2, 3, 5, 9, 30])
            actual = ids(
                await repo._select(
                    Plan, "plan", filters={"user_id": "u1"}, order_by="timestamp", descending=descending,
                    offset=offset, limit=limit,
                )
            )
            expected = _reference_ids(
                state_docs, legacy_docs, user="u1", descending=descending, offset=offset, limit=limit
            )
            assert actual == expected, (offset, limit, descending, state_docs, legacy_docs)
            checked += 1
    assert checked == iterations * 4


@pytest.mark.asyncio
async def test_limited_dual_read_issues_bounded_paged_legacy_queries(account: _Account) -> None:
    account.seed(STATE, plan_doc("s1", t=5000))
    account.seed(LEGACY, *[plan_doc(f"l{i}", t=i) for i in range(1, 1201)])
    repo = make_repo(user_id="u1")

    small = await repo.get_all_plans("u1", limit=3)
    assert ids(small) == ["s1", "l1200", "l1199"]
    window = re.compile(r"OFFSET (\d+) LIMIT (\d+)$")
    state_windows = [window.search(op[2]).groups() for op in account.ops_of("query", STATE) if op[2].startswith("SELECT *")]
    legacy_windows = [window.search(op[2]).groups() for op in account.ops_of("query", LEGACY)]
    assert state_windows == [("0", "3")]
    assert legacy_windows == [("0", "25")]  # one bounded page, not the whole container

    account.ops.clear()
    deep = await repo.get_all_plans("u1", limit=1000)
    assert ids(deep) == ["s1"] + [f"l{i}" for i in range(1200, 201, -1)]
    legacy_limits = [int(window.search(op[2]).group(2)) for op in account.ops_of("query", LEGACY)]
    assert legacy_limits and max(legacy_limits) <= 500
    existence_sizes = [len(op[3]["@ids"]) for op in account.ops_of("query", STATE) if op[2] == _EXISTS]
    assert existence_sizes and max(existence_sizes) <= 500


@pytest.mark.asyncio
async def test_primary_only_repository_passes_the_window_straight_to_sql(account: _Account) -> None:
    for state in (None, LEGACY):  # no state container, or one equal to the legacy name: a single container
        account.ops.clear()
        account.containers[LEGACY] = [plan_doc(f"p{i}", t=i) for i in range(1, 8)]
        repo = make_repo(user_id="u1", state=state)

        page = await repo._select(
            Plan, "plan", filters={"user_id": "u1"}, order_by="timestamp", descending=True, offset=2, limit=3
        )
        assert ids(page) == ["p5", "p4", "p3"]
        queries = account.ops_of("query")
        assert len(queries) == 1 and queries[0][1] == LEGACY
        assert queries[0][2].endswith("ORDER BY c.timestamp DESC OFFSET 2 LIMIT 3")

        tail = await repo._select(
            Plan, "plan", filters={"user_id": "u1"}, order_by="timestamp", descending=True, offset=5
        )
        assert ids(tail) == ["p2", "p1"]  # an offset without a limit is applied locally
        assert "OFFSET" not in account.ops_of("query")[-1][2]


@pytest.mark.asyncio
async def test_message_limit_semantics_are_preserved(account: _Account) -> None:
    account.seed(STATE, message_doc("m3", "s1", "p1", t=3), message_doc("m1", "s1", "p1", t=1))
    account.seed(LEGACY, message_doc("m2", "s1", "p1", t=2))
    repo = make_repo(user_id="u1")
    assert ids(await repo.get_messages_by_session("s1")) == ["m1", "m2", "m3"]
    assert ids(await repo.get_messages_by_session("s1", limit=2)) == ["m1", "m2"]
    assert ids(await repo.get_messages_by_session("s1", limit=0)) == ["m1", "m2", "m3"]  # 0 means unlimited


@pytest.mark.asyncio
async def test_get_messages_applies_plan_and_step_filters_across_both_sources(account: _Account) -> None:
    account.seed(STATE, message_doc("m1", "s1", "p1", t=1, step="st1"), message_doc("m2", "s1", "p1", t=2, step="st2"))
    account.seed(LEGACY, message_doc("m3", "s1", "p1", t=3, step="st1"), message_doc("m4", "s1", "p2", t=4, step="st1"))
    repo = make_repo(user_id="u1")
    assert ids(await repo.get_messages("s1")) == ["m1", "m2", "m3", "m4"]
    assert ids(await repo.get_messages("s1", plan_id="p1")) == ["m1", "m2", "m3"]
    assert ids(await repo.get_messages("s1", plan_id="p1", step_id="st1")) == ["m1", "m3"]


# ============================================================================
# Query hygiene: allow-listed identifiers, bound values, validation before network
# ============================================================================


@pytest.mark.asyncio
async def test_values_are_bound_parameters_and_identifiers_come_from_allow_lists(account: _Account) -> None:
    hostile = "s1' OR 1=1 --"
    assert await make_repo(user_id="u1").get_session(hostile) is None
    queries = account.ops_of("query")
    assert queries and all(hostile not in op[2] for op in queries)
    assert any(hostile in op[3].values() for op in queries)

    account.ops.clear()
    repo = make_repo(user_id="u1")
    for bad_filters in ({"session_id=1 OR c.x": "v"}, {"data_type": "plan"}, {"c.id": "v"}):
        with pytest.raises(ValueError, match="Unsupported filter"):
            await repo._select(Plan, "plan", filters=bad_filters)
    with pytest.raises(ValueError, match="Unsupported order field"):
        await repo._select(Plan, "plan", filters={}, order_by="timestamp; DROP")
    with pytest.raises(ValueError, match="non-negative"):
        await repo._select(Plan, "plan", filters={}, offset=-1, limit=1)
    with pytest.raises(ValueError, match="non-negative"):
        await repo._select(Plan, "plan", filters={}, limit=-1)
    assert account.ops == []  # every rejection happened before the store was even opened


@pytest.mark.asyncio
async def test_query_failure_raises_instead_of_reporting_no_results(account: _Account) -> None:
    account.query_error = RuntimeError("cosmos unavailable")
    with pytest.raises(RuntimeError, match="cosmos unavailable"):
        await make_repo(user_id="u1").get_session("s1")
    with pytest.raises(RuntimeError, match="cosmos unavailable"):
        await make_repo(user_id="u1").get_all_plans("u1")


# ============================================================================
# User isolation
# ============================================================================


@pytest.mark.asyncio
async def test_user_isolation_applies_to_both_sources(account: _Account) -> None:
    account.seed(STATE, plan_doc("p-u1", user="u1", t=3), plan_doc("p-u2", user="u2", t=4),
                 session_doc("sess-u1", "s1", user="u1", t=3), session_doc("sess-u2", "s2", user="u2", t=4))
    account.seed(LEGACY, plan_doc("p-u1-old", user="u1", t=1), plan_doc("p-u2-old", user="u2", t=2),
                 session_doc("sess-u1-old", "s1", user="u1", t=1), session_doc("sess-u2-old", "s2", user="u2", t=2))
    repo = make_repo(user_id="u1")

    assert (await repo.get_plan_by_session("s1")).id == "p-u1"  # newest of the caller's own plans
    assert await repo.get_plan("p-u2") is None and await repo.get_plan("p-u2-old") is None
    assert (await repo.get_plan("p-u1-old")).id == "p-u1-old"  # legacy-only, same owner: visible
    assert await repo.get_session("s2") is None
    assert ids(await repo.get_all_sessions()) == ["sess-u1", "sess-u1-old"]
    # an explicit user_id argument overrides the repository's user (preserved behaviour of get_all_sessions)
    assert ids(await repo.get_all_sessions(user_id="u2")) == ["sess-u2", "sess-u2-old"]


@pytest.mark.asyncio
async def test_get_all_plans_filters_by_the_explicit_user_not_the_repository_user(account: _Account) -> None:
    account.seed(STATE, plan_doc("p-u1", user="u1", t=1), plan_doc("p-u2", user="u2", t=2))
    repo = make_repo(user_id="u1")
    assert ids(await repo.get_all_plans("u2")) == ["p-u2"]  # preserved behaviour: only the argument is applied


@pytest.mark.asyncio
async def test_user_history_lists_the_users_plans_newest_first_with_step_counts(account: _Account) -> None:
    account.seed(
        STATE,
        plan_doc("p1", user="u1", t=2, goal="newest"),
        step_doc("st1", "p1", t=1),
        step_doc("st2", "p1", t=2),
        plan_doc("pX", user="u2", t=3),
    )
    account.seed(LEGACY, plan_doc("p0", user="u1", t=1, goal="older"))
    history = await make_repo(user_id="u1").get_user_history(limit=10)
    assert [item["plan_id"] for item in history] == ["p1", "p0"]
    assert [item["objective"] for item in history] == ["newest", "older"]
    assert [item["steps_count"] for item in history] == [2, 0]
    assert {item["user_id"] for item in history} == {"u1"}


@pytest.mark.asyncio
async def test_user_history_without_a_user_returns_nothing_and_does_not_query(account: _Account) -> None:
    assert await make_repo().get_user_history() == []
    assert account.ops == []


# ============================================================================
# Deletes: state container only, partition-scoped (rule L-5)
# ============================================================================


@pytest.mark.asyncio
async def test_delete_session_is_state_only_and_partition_scoped(account: _Account) -> None:
    account.seed(
        STATE,
        session_doc("sess", "s1"), plan_doc("p1", session="s1"), message_doc("m1", "s1", "p1"),
        plan_doc("p-other", session="s2"),
    )
    repo = make_repo(user_id="u1")

    await repo.delete_session("s1")

    assert account.ids(STATE) == ["p-other"]
    assert {(op[1], op[3]) for op in account.ops_of("delete")} == {(STATE, "s1")}
    assert {op[2] for op in account.ops_of("delete")} == {"sess", "p1", "m1"}
    assert [op[4] for op in account.ops_of("query", STATE)] == ["s1"]  # scoped by partition key
    assert account.ids(LEGACY) == [] and account.ops_of("delete", LEGACY) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_state_copy", [False, True])
async def test_delete_refuses_legacy_session_before_any_mutation(
    account: _Account, with_state_copy: bool
) -> None:
    account.seed(LEGACY, plan_doc("p1-old", session="s1"))
    if with_state_copy:
        account.seed(STATE, plan_doc("p1-old", session="s1"))
    before = copy.deepcopy(account.containers)
    repo = make_repo(user_id="u1")
    with pytest.raises(repository_module.LegacySessionReadOnlyError, match="read-only legacy"):
        await repo.delete_session("s1")
    assert (await repo.get_plan("p1-old")) is not None
    assert account.containers == before
    assert account.ops_of("delete") == []


@pytest.mark.asyncio
async def test_delete_plan_and_related_removes_only_that_plans_documents_from_the_state_container(
    account: _Account,
) -> None:
    account.seed(
        STATE,
        plan_doc("p1"), step_doc("st1", "p1"), message_doc("m1", "s1", "p1"),
        plan_doc("p2"), step_doc("st2", "p2"),
    )
    await make_repo(user_id="u1").delete_plan_and_related("p1", "s1")
    assert account.ids(STATE) == ["p2", "st2"]
    assert {(op[1], op[3]) for op in account.ops_of("delete")} == {(STATE, "s1")}


# ============================================================================
# Lifecycle
# ============================================================================


@pytest.mark.asyncio
async def test_concurrent_first_use_opens_exactly_one_store(account: _Account) -> None:
    repo = make_repo(user_id="u1")
    await asyncio.gather(*(repo.ensure_initialized() for _ in range(8)))
    assert len(account.ops_of("store_init")) == 1 and len(account.ops_of("open")) == 1


@pytest.mark.asyncio
async def test_initialize_failure_closes_store_and_credential_and_can_be_retried(account: _Account) -> None:
    account.open_error = RuntimeError("no network")
    repo = make_repo()
    with pytest.raises(RuntimeError, match="no network"):
        await repo.initialize()
    assert [op[0] for op in account.ops if op[0] in {"close", "credential_close"}] == ["close", "credential_close"]

    account.open_error = None
    await repo.initialize()
    assert len(account.ops_of("open")) == 1


@pytest.mark.asyncio
async def test_close_releases_the_store_before_the_credential_and_the_repository_can_reopen(
    account: _Account,
) -> None:
    repo = make_repo(user_id="u1")
    await repo.initialize()
    await repo.close()
    assert [op[0] for op in account.ops] == ["store_init", "open", "close", "credential_close"]

    assert await repo.get_session("s1") is None  # transparently re-initializes
    assert len(account.ops_of("open")) == 2
    await repo.close()
    await repo.close()  # idempotent


@pytest.mark.asyncio
async def test_async_context_manager_closes_even_when_the_body_raises(account: _Account) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        async with make_repo(user_id="u1") as repo:
            await repo.get_session("s1")
            raise RuntimeError("boom")
    assert len(account.ops_of("close")) == 1 and len(account.ops_of("credential_close")) == 1


# ============================================================================
# GET /api/history through the real router and the real repository
# ============================================================================


@pytest.fixture()
def history_client(account: _Account, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("ALLOW_DEV_SAMPLE_USER", raising=False)
    configure_test_auth(monkeypatch)
    orchestrator = SimpleNamespace(
        cosmos=SimpleNamespace(
            endpoint="https://cosmos.example",
            database_name="finagent",
            container_name=LEGACY,
            tenant_id=None,
            client_id=None,
            state_container_name=STATE,
        )
    )
    app = FastAPI()
    app.include_router(orch_router.router)
    app.dependency_overrides[orch_router.get_task_orchestrator] = lambda: orchestrator
    return TestClient(app)


def test_history_route_returns_only_the_callers_plans_and_closes_the_repository(
    history_client: TestClient, account: _Account
) -> None:
    account.seed(
        STATE,
        plan_doc("p-new", user="u1", t=3, goal="new"), step_doc("st1", "p-new", t=1), plan_doc("p-x", user="u2", t=9),
    )
    account.seed(LEGACY, plan_doc("p-old", user="u1", t=1, goal="old"), plan_doc("p-y", user="u2", t=8))

    response = history_client.get("/api/history?limit=5", headers=bearer_headers("u1"))

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["plan_id"] for item in body] == ["p-new", "p-old"]
    assert [item["steps_count"] for item in body] == [1, 0]
    assert {item["user_id"] for item in body} == {"u1"}
    assert len(account.ops_of("close")) == 1 and len(account.ops_of("credential_close")) == 1
    assert account.ops_of("create") == [] and account.ops_of("upsert") == [] and account.ops_of("delete") == []


def test_history_route_closes_the_repository_when_the_read_fails(
    history_client: TestClient, account: _Account
) -> None:
    account.query_error = RuntimeError("cosmos unavailable")
    response = history_client.get("/api/history", headers=bearer_headers("u1"))
    assert response.status_code == 500
    assert len(account.ops_of("close")) == 1 and len(account.ops_of("credential_close")) == 1


def test_history_route_still_requires_authentication(history_client: TestClient, account: _Account) -> None:
    assert history_client.get("/api/history").status_code == 401
    assert account.ops == []
