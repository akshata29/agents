"""Session identifier rules shared by the API, the in-memory session store and the Cosmos repository.

Session ids are chosen by the browser, so they are treated as *untrusted labels*: they are length/charset
restricted (no ``/ \\ ? #`` which Cosmos forbids in ids, no whitespace, no control characters) and ownership is
bound to the authenticated principal at first claim. A session id is never an authorisation credential.
"""

from __future__ import annotations

import re

SESSION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$"
_SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)


def validate_session_id(value: object) -> str:
    """Return ``value`` when it is a well-formed session id; raise ``ValueError`` (no echo of the value) otherwise."""
    if not isinstance(value, str) or not _SESSION_ID_RE.match(value):
        raise ValueError("invalid session id")
    return value


__all__ = ["SESSION_ID_PATTERN", "validate_session_id"]
