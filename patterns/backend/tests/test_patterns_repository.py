"""PatternRepository over ``accelerator_common.CosmosStore`` (store double records the queries)."""

from __future__ import annotations

import pytest

from persistence.pattern_repository import PatternRepository
from persistence.persistence_models import PatternExecution, PatternSession


class _Store:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.upserts = []
        self.queries = []

    async def upsert(self, container, item):
        self.upserts.append((container, dict(item)))
        return item

    async def query(self, container, query, parameters=None, *, partition_key=None):
        self.queries.append((container, query, {p["name"]: p["value"] for p in parameters or []}, partition_key))
        return list(self.rows)


@pytest.mark.asyncio
async def test_create_serialises_json_safe_documents():
    store = _Store()
    repo = PatternRepository(store, "patterns")
    await repo.create_session(PatternSession(session_id="s1", user_id="u1"))
    await repo.create_execution(PatternExecution(id="e1", execution_id="e1", session_id="s1", user_id="u1", pattern="sequential", task="t"))
    container, session_doc = store.upserts[0]
    assert container == "patterns" and session_doc["data_type"] == "session"
    assert isinstance(session_doc["created_at"], str)  # ISO string, not datetime
    assert store.upserts[1][1]["id"] == "e1"


@pytest.mark.asyncio
async def test_every_read_is_scoped_to_the_user_and_partition():
    store = _Store()
    repo = PatternRepository(store, "patterns")
    await repo.get_session("s1", "u1")
    await repo.get_executions_by_session("s1", "u1")
    await repo.get_executions_by_user("u1", 10)
    await repo.get_all_sessions("u1", 5)
    for _, query, params, _pk in store.queries:
        assert "c.user_id=@u" in query and params["@u"] == "u1"
    assert store.queries[0][3] == "s1" and store.queries[1][3] == "s1"  # partition-scoped point queries


@pytest.mark.asyncio
async def test_update_execution_merges_fields_and_rejects_foreign_executions():
    row = PatternExecution(id="e1", execution_id="e1", session_id="s1", user_id="u1", pattern="p", task="t").model_dump(mode="json")
    store = _Store([row])
    repo = PatternRepository(store, "patterns")
    await repo.update_execution("e1", "s1", "u1", {"status": "completed", "progress": 1.0, "not_a_field": 1})
    saved = store.upserts[-1][1]
    assert saved["status"] == "completed" and saved["progress"] == 1.0 and "not_a_field" not in saved

    empty = PatternRepository(_Store([]), "patterns")  # another user's id matches no row
    with pytest.raises(ValueError):
        await empty.update_execution("e1", "s1", "intruder", {"status": "completed"})
    with pytest.raises(ValueError):
        await empty.touch_session("s1", "intruder")
