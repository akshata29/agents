"""Bounded process-local storage for validated native public-client sessions."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic import SecretStr

from .interfaces import IQUnavailable

_MAX_USERS = 32
_IDLE_SECONDS = 3600
logger = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class NativeTokenProof:
    """Previously validated scope and expiry for one opaque token."""

    fingerprint: bytes
    scopes: tuple[str, ...]
    expires_on: float


@dataclass(repr=False)
class NativeUserSession:
    """In-memory client and identity proof for one validated user."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    revoked: threading.Event = field(default_factory=threading.Event)
    client: Any = None
    identity_token: SecretStr | None = None
    nonce: SecretStr | None = None
    identity_expires_on: float = 0
    home_account_id: str | None = None
    token_proofs: dict[str, NativeTokenProof] = field(default_factory=dict)
    generation: int = 0
    active: int = 0
    last_used: float = field(default_factory=time.monotonic)

    def discard(self) -> None:
        """Drop references to the client and its in-memory credentials."""
        self.generation += 1
        client, self.client = self.client, None
        self.identity_token = None
        self.nonce = None
        self.identity_expires_on = 0
        self.home_account_id = None
        self.token_proofs.clear()
        http_client = getattr(client, "http_client", None)
        close = getattr(http_client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("iq.native_cache.client_close_failed")


class NativePublicClientCache:
    """Keep separate in-memory MSAL clients per validated tenant, user, and app."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[tuple[str, str, str], NativeUserSession] = {}

    def checkout(self, key: tuple[str, str, str]) -> NativeUserSession:
        """Lease a bounded session for a validated identity key."""
        with self._lock:
            now = time.monotonic()
            for old_key, old in list(self._sessions.items()):
                if not old.active and now - old.last_used >= _IDLE_SECONDS:
                    old.revoked.set()
                    old.discard()
                    del self._sessions[old_key]
            session = self._sessions.get(key)
            if session is None:
                if len(self._sessions) >= _MAX_USERS:
                    idle = [(old_key, old) for old_key, old in self._sessions.items() if not old.active]
                    if not idle:
                        raise IQUnavailable("native_session_capacity_exceeded")
                    old_key, old = min(idle, key=lambda pair: pair[1].last_used)
                    old.revoked.set()
                    old.discard()
                    del self._sessions[old_key]
                session = NativeUserSession()
                self._sessions[key] = session
            session.active += 1
            return session

    def release(self, session: NativeUserSession) -> None:
        """Release a lease and discard a revoked session when idle."""
        with self._lock:
            session.active -= 1
            session.last_used = time.monotonic()
            if session.revoked.is_set() and not session.active:
                session.discard()

    def invalidate(self, key: tuple[str, str, str], session: NativeUserSession) -> None:
        """Revoke one session without blocking an in-flight SDK call."""
        with self._lock:
            if self._sessions.get(key) is session:
                del self._sessions[key]
            session.revoked.set()
            if not session.active:
                session.discard()

    def clear(self) -> None:
        """Invalidate sessions at application shutdown without waiting for SDK workers."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                session.revoked.set()
                if not session.active:
                    session.discard()
