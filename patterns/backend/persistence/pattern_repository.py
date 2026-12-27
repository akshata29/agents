"""
Domain repository for pattern sessions / executions.

Infrastructure (keyless Entra credential, Cosmos client lifecycle, not-found handling) lives in
``accelerator_common.persistence.CosmosStore``; this module only holds the pattern data model and
queries. Every read is scoped to the authenticated ``user_id`` so one caller can never read another
caller's sessions or executions. The container (partition key ``/session_id``) is provisioned by
infrastructure; keyless data-plane RBAC cannot create containers, so none is created here.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from accelerator_common.persistence import CosmosStore

from .persistence_models import PatternExecution, PatternSession

logger = logging.getLogger(__name__)

SESSION_TYPE = "session"
EXECUTION_TYPE = "pattern_execution"


def _dump(model: Any) -> Dict[str, Any]:
    return model.model_dump(mode="json")


class PatternRepository:
    """Session + execution persistence for the patterns API."""

    def __init__(self, store: CosmosStore, container: str) -> None:
        self._store = store
        self._container = container

    # -- sessions ------------------------------------------------------------------------------
    async def create_session(self, session: PatternSession) -> PatternSession:
        await self._store.upsert(self._container, _dump(session))
        return session

    async def get_session(self, session_id: str, user_id: str) -> Optional[PatternSession]:
        rows = await self._store.query(
            self._container,
            "SELECT * FROM c WHERE c.session_id=@s AND c.user_id=@u AND c.data_type=@t",
            [
                {"name": "@s", "value": session_id},
                {"name": "@u", "value": user_id},
                {"name": "@t", "value": SESSION_TYPE},
            ],
            partition_key=session_id,
        )
        return PatternSession(**rows[0]) if rows else None

    async def touch_session(self, session_id: str, user_id: str) -> None:
        session = await self.get_session(session_id, user_id)
        if session is None:
            raise ValueError("session not found")
        session.last_active = datetime.now(timezone.utc)
        await self._store.upsert(self._container, _dump(session))

    async def get_all_sessions(self, user_id: str, limit: int = 50) -> List[PatternSession]:
        rows = await self._store.query(
            self._container,
            "SELECT * FROM c WHERE c.data_type=@t AND c.user_id=@u ORDER BY c.created_at DESC OFFSET 0 LIMIT @n",
            [
                {"name": "@t", "value": SESSION_TYPE},
                {"name": "@u", "value": user_id},
                {"name": "@n", "value": int(limit)},
            ],
        )
        return [PatternSession(**row) for row in rows]

    # -- executions ----------------------------------------------------------------------------
    async def create_execution(self, execution: PatternExecution) -> PatternExecution:
        await self._store.upsert(self._container, _dump(execution))
        return execution

    async def get_execution(self, execution_id: str, session_id: str, user_id: str) -> Optional[PatternExecution]:
        rows = await self._store.query(
            self._container,
            "SELECT * FROM c WHERE c.execution_id=@e AND c.user_id=@u AND c.data_type=@t",
            [
                {"name": "@e", "value": execution_id},
                {"name": "@u", "value": user_id},
                {"name": "@t", "value": EXECUTION_TYPE},
            ],
            partition_key=session_id,
        )
        return PatternExecution(**rows[0]) if rows else None

    async def update_execution(self, execution_id: str, session_id: str, user_id: str, updates: Dict[str, Any]) -> None:
        execution = await self.get_execution(execution_id, session_id, user_id)
        if execution is None:
            raise ValueError("execution not found")
        for key, value in updates.items():
            if hasattr(execution, key):
                setattr(execution, key, value)
        await self._store.upsert(self._container, _dump(execution))

    async def get_executions_by_session(self, session_id: str, user_id: str) -> List[PatternExecution]:
        rows = await self._store.query(
            self._container,
            "SELECT * FROM c WHERE c.session_id=@s AND c.user_id=@u AND c.data_type=@t ORDER BY c.started_at DESC",
            [
                {"name": "@s", "value": session_id},
                {"name": "@u", "value": user_id},
                {"name": "@t", "value": EXECUTION_TYPE},
            ],
            partition_key=session_id,
        )
        return [PatternExecution(**row) for row in rows]

    async def get_executions_by_user(self, user_id: str, limit: int = 50) -> List[PatternExecution]:
        rows = await self._store.query(
            self._container,
            "SELECT * FROM c WHERE c.user_id=@u AND c.data_type=@t ORDER BY c.started_at DESC OFFSET 0 LIMIT @n",
            [
                {"name": "@u", "value": user_id},
                {"name": "@t", "value": EXECUTION_TYPE},
                {"name": "@n", "value": int(limit)},
            ],
        )
        return [PatternExecution(**row) for row in rows]
