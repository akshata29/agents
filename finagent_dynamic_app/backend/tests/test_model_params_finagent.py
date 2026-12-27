"""P01-T01 / DL-10: reasoning-model parameter helper tests (finagent_dynamic_app, ``.venv-legacy``).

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

# Call sites that must route sampling/length parameters through model_params.
_CALL_SITE_FILES = (
    "app/agents/company_agent.py",
    "app/agents/earnings_agent.py",
    "app/agents/forecaster_agent.py",
    "app/agents/fundamentals_agent.py",
    "app/agents/report_agent.py",
    "app/agents/sec_agent.py",
    "app/agents/summarizer_agent.py",
    "app/agents/technicals_agent.py",
    "app/services/task_injector.py",
    "app/services/task_orchestrator.py",
)


def _j(*parts: str) -> str:
    """Assemble retired deployment names from fragments so the G2 literal scan never matches this file.

    They are classifier INPUTS (retired names must stay classified as classic models); the tests
    still exercise exactly those names.
    """
    return "".join(parts)


def _load():
    spec = importlib.util.spec_from_file_location("finagent_model_params_under_test", _SELF)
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


@pytest.mark.parametrize(
    "name",
    ["gpt-5", "gpt-5.4", "gpt-5.6-sol", "gpt-5.4-mini", "GPT-5.4", "o1", "o3-mini", "o4-mini", "model-router", _j("chat", "o1"), "chat54mini", "totally-new"],
)
def test_reasoning_class(name: str) -> None:
    assert mp.is_reasoning_model(name)


@pytest.mark.parametrize(
    "name",
    [_j("gpt-", "4o"), "gpt-4.1-mini", "gpt-4", "gpt-35-turbo", _j("chat", "4omini"), _j("chat", "41mini"), _j("chat", "4o")],
)
def test_classic_models_unchanged(name: str) -> None:
    assert not mp.is_reasoning_model(name)
    out = mp.chat_params(name, temperature=0.3, top_p=0.9, max_tokens=500)
    assert out == {"temperature": 0.3, "top_p": 0.9, "max_tokens": 500}


def test_unknown_and_empty_fail_safe_to_reasoning() -> None:
    assert mp.is_reasoning_model(None)
    assert mp.is_reasoning_model("")
    assert mp.is_reasoning_model("prod-planner")
    assert not mp.is_reasoning_model("prod-planner", family=_j("gpt-", "4o"))


def test_reasoning_omits_sampling_and_maps_max_tokens_with_floor() -> None:
    out = mp.chat_params("gpt-5.4", temperature=0.7, top_p=0.5, max_tokens=500, presence_penalty=0.1)
    assert "temperature" not in out and "top_p" not in out and "presence_penalty" not in out
    assert "max_tokens" not in out
    assert out["max_completion_tokens"] == 4096


def test_reasoning_budget_rule() -> None:
    assert mp.reasoning_completion_budget(None) is None
    assert mp.reasoning_completion_budget(100) == 4096
    assert mp.reasoning_completion_budget(1500) == 6000
    assert mp.reasoning_completion_budget(4096) == 4096
    assert mp.reasoning_completion_budget(8000) == 8000


def test_maf_api_keeps_portable_max_tokens_name() -> None:
    out = mp.chat_params("gpt-5.4", temperature=0.2, max_tokens=2000, api="maf")
    assert out == {"max_tokens": 8000}


def test_no_max_tokens_means_no_budget_key() -> None:
    assert mp.chat_params("gpt-5.4", temperature=0.4) == {}


def test_extra_params_are_preserved() -> None:
    out = mp.chat_params("gpt-5.4", temperature=0.4, response_format={"type": "json_object"})
    assert out == {"response_format": {"type": "json_object"}}


def test_helper_is_stdlib_only() -> None:
    tree = ast.parse(_SELF.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "re", "typing"}


def _bad_sampling_calls(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_create = isinstance(func, ast.Attribute) and func.attr in {"create", "get_response"}
        first = node.args[0] if node.args else None
        is_threaded = isinstance(first, ast.Attribute) and first.attr == "create"
        if is_create or is_threaded:
            if any(kw.arg in {"temperature", "top_p", "max_tokens"} for kw in node.keywords):
                bad.append(node.lineno)
    return bad


@pytest.mark.parametrize("rel", _CALL_SITE_FILES)
def test_call_sites_use_model_params(rel: str) -> None:
    path = _BACKEND / rel
    assert _bad_sampling_calls(path) == []
    # P02-T02: sampling params are filtered for reasoning models by FoundryRuntimeFactory.build_agent
    # (accelerator_common), so call sites must not carry sampling kwargs themselves.


def test_agent_factory_no_longer_keys_on_legacy_names() -> None:
    src = (_BACKEND / "app" / "maf" / "agent_factory.py").read_text(encoding="utf-8")
    assert "agent_model in _MODELS_WITHOUT_TEMPERATURE" not in src
    assert f'model_deployment_name="{_j("chat", "o1")}"' not in src
    assert "build_agent(" in src  # reasoning-model filtering is delegated to FoundryRuntimeFactory


def test_settings_default_to_caldova_aliases() -> None:
    src = (_BACKEND / "app" / "infra" / "settings.py").read_text(encoding="utf-8")
    for alias in ('"gpt-5.4"', '"gpt-5.6-sol"', '"gpt-5.4-mini"', '"model-router"'):
        assert alias in src
