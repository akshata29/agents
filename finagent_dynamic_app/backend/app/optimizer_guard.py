"""Protect approved disclosure and abstention blocks from runtime prompt optimization."""

from __future__ import annotations

import re
from typing import List, Tuple

_MARKER = re.compile(r"<<PROTECTED:([A-Z0-9_-]+) (BEGIN|END)>>")


class ProtectedPromptMutationError(RuntimeError):
    """A candidate prompt changed, removed, or malformed an approved protected block."""


def _protected_blocks(prompt: str) -> List[Tuple[str, str]]:
    blocks: List[Tuple[str, str]] = []
    active_name = None
    content_start = 0
    for marker in _MARKER.finditer(prompt):
        name, edge = marker.groups()
        if edge == "BEGIN":
            if active_name is not None:
                raise ProtectedPromptMutationError("Protected prompt blocks cannot be nested")
            active_name = name
            content_start = marker.end()
        else:
            if active_name != name:
                raise ProtectedPromptMutationError("Protected prompt block markers are unbalanced")
            blocks.append((name, prompt[content_start:marker.start()]))
            active_name = None
    if active_name is not None:
        raise ProtectedPromptMutationError("Protected prompt block is missing its end marker")
    return blocks


def assert_protected_blocks_unchanged(approved_prompt: str, candidate_prompt: str) -> None:
    """Reject candidate prompts unless all approved protected blocks remain byte-for-byte equal."""
    approved = _protected_blocks(approved_prompt)
    if approved and _protected_blocks(candidate_prompt) != approved:
        raise ProtectedPromptMutationError("Candidate prompt changed an approved protected block")
