"""P01-T01 / DL-10: reasoning-model parameter helper tests (advisor_productivity_app, ``.venv-legacy``).

The helper is loaded by file path (several backends share a top-level ``app`` package).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_REPO = _BACKEND.parents[1]
_SELF = _BACKEND / "app" / "infra" / "model_params.py"
_COPIES = (
    _REPO / "finagent_dynamic_app" / "backend" / "app" / "infra" / "model_params.py",
    _REPO / "deep_research_app" / "backend" / "app" / "maf" / "model_params.py",
    _REPO / "advisor_productivity_app" / "backend" / "app" / "infra" / "model_params.py",
)
_PINNED = _REPO / "scripts" / "legacy_model_params.sha256"

# Agent modules that used to hold the 8 unconditional ``temperature=`` call sites named in the P01 plan. P02-T04 moved
# every model call behind the shared factory / ``AdvisorLLM``, which owns the sampling options.
_CALL_SITE_FILES = (
    "app/agents/recommendation_agent.py",
    "app/agents/entity_pii_agent.py",
    "app/agents/sentiment_agent.py",
    "app/agents/summarization_agent.py",
)
_SAMPLING_KEYWORDS = frozenset({"temperature", "top_p", "max_tokens"})


def _load():
    spec = importlib.util.spec_from_file_location("advisor_model_params_under_test", _SELF)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


mp = _load()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_three_copies_are_byte_identical_and_match_pinned_checksum() -> None:
    hashes = {str(p): _sha(p) for p in _COPIES}
    assert len(set(hashes.values())) == 1, hashes
    pinned = [ln.strip() for ln in _PINNED.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    assert pinned == [next(iter(hashes.values()))]


@pytest.mark.parametrize("name", ["gpt-5.4", "gpt-5.6-sol", "gpt-5.4-mini", "o3-mini", "model-router", "new-alias"])
def test_reasoning_class_omits_temperature(name: str) -> None:
    out = mp.chat_params(name, temperature=0.3, response_format={"type": "json_object"})
    assert "temperature" not in out
    assert out["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("name", ["gpt-4", "gpt-4o", "gpt-4.1-mini", "gpt-35-turbo"])
def test_classic_models_unchanged(name: str) -> None:
    assert mp.chat_params(name, temperature=0.3, max_tokens=500) == {"temperature": 0.3, "max_tokens": 500}


def test_reasoning_max_tokens_mapping_and_floor() -> None:
    assert mp.chat_params("gpt-5.4", max_tokens=500) == {"max_completion_tokens": 4096}
    assert mp.chat_params("gpt-5.4", max_tokens=1500) == {"max_completion_tokens": 6000}
    assert mp.chat_params("gpt-5.4", max_tokens=9000) == {"max_completion_tokens": 9000}


def test_helper_is_stdlib_only() -> None:
    tree = ast.parse(_SELF.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "re", "typing"}


def _calls(path: Path) -> list[ast.Call]:
    return [n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(n, ast.Call)]


@pytest.mark.parametrize("rel", _CALL_SITE_FILES)
def test_agents_have_no_direct_sampling_call_sites(rel: str) -> None:
    """The retired premise (agents call ``chat.completions.create(**chat_params(...))``) is replaced by its successor:
    no agent calls a client ``create`` or passes sampling options; the shared factory / ``AdvisorLLM`` owns them."""
    calls = _calls(_BACKEND / rel)
    assert not [c for c in calls if isinstance(c.func, ast.Attribute) and c.func.attr == "create"]
    assert not [kw.arg for c in calls for kw in c.keywords if kw.arg in _SAMPLING_KEYWORDS]


def test_settings_default_to_caldova_aliases() -> None:
    src = (_BACKEND / "app" / "infra" / "settings.py").read_text(encoding="utf-8")
    for alias in ('"gpt-5.4"', '"gpt-5.6-sol"', '"gpt-5.4-mini"', '"model-router"'):
        assert alias in src
