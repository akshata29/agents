"""Advisor session repository over the shared keyless ``CosmosStore`` (P02-T04).

Infrastructure concerns (Entra credential, client lifecycle, not-found handling) live in
``accelerator_common.persistence.CosmosStore``. This module holds only the Advisor data model and queries:

* **Owner-scoped everywhere.** Every read/update/delete takes the authenticated ``user_id`` and treats another
  owner's session exactly like a missing one, so a session id is never a credential and there is no
  existence oracle. A save claims the session for the caller on first write and refuses (``SessionOwnershipError``)
  to touch a document owned by someone else.
* **Redacted content only.** ``save_session`` re-checks that every transcript segment carries the redaction
  marker and, when ``require_managed_redaction`` is set (any production-like process), that it came from the managed
  Azure AI Language service, so a regex-only (local-dev) transcript cannot be persisted outside local development.
* **No runtime database or container creation.** Keyless data-plane RBAC cannot create resources and the container
  (``advisor_sessions``, partition key ``/session_id``) is provisioned by infrastructure. Nothing here creates it.
* **No legacy dual-read.** The former ``advisor_productivity`` / ``sessions`` location may hold raw transcripts and
  client names; it is intentionally not read.

Logging carries only counts and exception type names, never queries, ids, or content (``CosmosStore`` follows the
same rule).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from accelerator_common.persistence import CosmosStore

from ..models.persistence_models import DOC_TYPE, AdvisorSession, SessionSearchResult, session_doc_id

logger = logging.getLogger(__name__)

_MANAGED_OR_EMPTY = frozenset({"azure_language_pii", "empty"})
_UPDATABLE_FIELDS = frozenset(
    {
        "status",
        "ended_at",
        "duration_seconds",
        "transcript",
        "total_words",
        "exchange_count",
        "sentiment_data",
        "recommendations",
        "entities",
        "summaries",
        "client_profile",
        "investment_readiness_score",
        "risk_tolerance",
        "key_topics",
        "key_phrases",
        "decisions_count",
        "action_items_count",
        "transcription_confidence",
        "redaction",
    }
)


class SessionOwnershipError(PermissionError):
    """The session already exists and belongs to a different authenticated owner."""


class UnredactedContentError(ValueError):
    """A session carried transcript content that was not redacted by the managed service."""


def _exists_error() -> type:
    try:
        from azure.cosmos.exceptions import CosmosResourceExistsError

        return CosmosResourceExistsError
    except ImportError:  # pragma: no cover - azure-cosmos is a base dependency
        return KeyError


class AdvisorSessionRepository:
    """Session persistence for the Advisor API. See the module docstring for the guarantees."""

    def __init__(self, store: CosmosStore, container: str, *, require_managed_redaction: bool = True) -> None:
        self._store = store
        self._container = container
        self._require_managed = bool(require_managed_redaction)

    # ------------------------------------------------------------------------------------------ guards
    def _assert_redacted(self, session: AdvisorSession) -> None:
        for segment in session.transcript:
            source = (segment.get("redaction") or {}).get("source")
            if self._require_managed and source not in _MANAGED_OR_EMPTY:
                raise UnredactedContentError("transcript was not redacted by the managed PII service")

    @staticmethod
    def _dump(session: AdvisorSession) -> Dict[str, Any]:
        return session.model_dump(mode="json")

    async def _read_raw(self, session_id: str) -> Optional[Dict[str, Any]]:
        return await self._store.read(self._container, session_doc_id(session_id), session_id)

    # ------------------------------------------------------------------------------------------ sessions
    async def save_session(self, session: AdvisorSession) -> AdvisorSession:
        """Create (claim) or update the caller's session; refuse to overwrite another owner's session."""
        self._assert_redacted(session)
        body = self._dump(session)
        existing = await self._read_raw(session.session_id)
        if existing is None:
            try:
                await self._store.create(self._container, body)
                return session
            except _exists_error():  # lost a claim race; fall through to the owner check
                existing = await self._read_raw(session.session_id)
        if existing is not None and str(existing.get("user_id")) != session.user_id:
            raise SessionOwnershipError("session belongs to a different owner")
        await self._store.upsert(self._container, body)
        return session

    async def get_session(self, session_id: str, user_id: str) -> Optional[AdvisorSession]:
        """The caller's session, or ``None`` when it does not exist *or belongs to someone else*."""
        row = await self._read_raw(session_id)
        if not row or row.get("data_type") != DOC_TYPE or str(row.get("user_id")) != user_id:
            return None
        return AdvisorSession(**row)

    async def update_session(self, session_id: str, user_id: str, updates: Dict[str, Any]) -> Optional[AdvisorSession]:
        """Apply an allow-listed partial update to the caller's session; ``None`` when not found/owned."""
        session = await self.get_session(session_id, user_id)
        if session is None:
            return None
        unknown = set(updates) - _UPDATABLE_FIELDS
        if unknown:
            raise ValueError("update contains non-updatable fields")
        merged = {**session.model_dump(), **updates}
        updated = AdvisorSession(**merged)
        self._assert_redacted(updated)
        await self._store.upsert(self._container, self._dump(updated))
        return updated

    async def get_all_sessions(
        self, user_id: str, limit: int = 50, status: Optional[str] = None
    ) -> List[SessionSearchResult]:
        """Lightweight list of the caller's sessions (no transcript content), newest first."""
        parameters = [
            {"name": "@t", "value": DOC_TYPE},
            {"name": "@u", "value": user_id},
            {"name": "@n", "value": int(limit)},
        ]
        status_clause = ""
        if status:
            status_clause = " AND c.status=@s"
            parameters.append({"name": "@s", "value": status})
        rows = await self._store.query(
            self._container,
            "SELECT c.session_id, c.created_at, c.ended_at, c.duration_seconds, c.status, c.exchange_count, "
            "c.investment_readiness_score, c.key_topics FROM c "
            f"WHERE c.data_type=@t AND c.user_id=@u{status_clause} ORDER BY c.created_at DESC OFFSET 0 LIMIT @n",
            parameters,
        )
        results: List[SessionSearchResult] = []
        for row in rows:
            try:
                results.append(SessionSearchResult(**row))
            except ValueError as exc:  # skip a malformed row without echoing it
                logger.warning("advisor.history.row_skipped error_type=%s", type(exc).__name__)
        return results

    async def delete_session(self, session_id: str, user_id: str) -> bool:
        """Delete the caller's session. ``False`` when it does not exist or belongs to someone else."""
        if await self.get_session(session_id, user_id) is None:
            return False
        return await self._store.delete(self._container, session_doc_id(session_id), session_id)

    async def archive_session(self, session_id: str, user_id: str) -> bool:
        """Mark the caller's session archived. ``False`` when it does not exist or belongs to someone else."""
        updated = await self.update_session(session_id, user_id, {"status": "archived"})
        return updated is not None


__all__ = ["AdvisorSessionRepository", "SessionOwnershipError", "UnredactedContentError"]
