"""P01-T01: SHA-256 parity of the three legacy ``model_params.py`` copies (stdlib-only, no legacy imports).

Skips when the legacy app trees are not present (for example inside ``Dockerfile.smoke``).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COPIES = {
    "finagent": REPO / "finagent_dynamic_app/backend/app/infra/model_params.py",
    "deep_research": REPO / "deep_research_app/backend/app/maf/model_params.py",
    "advisor": REPO / "advisor_productivity_app/backend/app/infra/model_params.py",
}
PINNED = REPO / "scripts/legacy_model_params.sha256"

pytestmark = pytest.mark.skipif(not all(p.exists() for p in COPIES.values()), reason="legacy app trees not present")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_three_copies_identical_sha256() -> None:
    digests = {name: _sha(p) for name, p in COPIES.items()}
    assert len(set(digests.values())) == 1, digests


def test_matches_pinned_checksum() -> None:
    pinned = [ln.strip() for ln in PINNED.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    assert pinned == [_sha(COPIES["finagent"])]


def test_legacy_helper_is_stdlib_only_and_does_not_import_accelerator_common() -> None:
    for path in COPIES.values():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                roots.add((node.module or "").split(".")[0])
        assert roots <= {"__future__", "re", "typing"}, (path, roots)


def test_legacy_and_common_classification_agree() -> None:
    spec = importlib.util.spec_from_file_location("legacy_mp", COPIES["finagent"])
    legacy = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(legacy)
    from accelerator_common.foundry import build_model_params, is_reasoning_model

    for name in ["gpt-5.4", "gpt-5.6-sol", "gpt-5.4-mini", "o1", "o3-mini", "model-router", "gpt-4o", "gpt-4.1-mini", "gpt-35-turbo", "mystery"]:
        assert legacy.is_reasoning_model(name) == is_reasoning_model(name), name
        assert legacy.chat_params(name, temperature=0.3, max_tokens=500) == build_model_params(name, temperature=0.3, max_tokens=500), name
