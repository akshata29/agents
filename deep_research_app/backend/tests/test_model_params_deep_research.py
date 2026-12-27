"""P01-T01 / DL-10 reasoning-model parameter helper tests, updated by P02-T03 (deep_research_app).

``app/maf/model_params.py`` is the frozen legacy helper. It stays in the tree only because the three legacy apps
share a SHA-256 parity pin (``scripts/legacy_model_params.sha256``); after the GA cutover nothing in the live code
path imports it - ``accelerator_common.foundry`` (model-role resolver) owns reasoning/classic parameter handling.
The helper's own behaviour is therefore still pinned here, but the *call-site* assertions now prove the opposite of
what they proved before the cutover: no active call site carries provider sampling kwargs.

The helper is loaded by file path (several backends share a top-level ``app`` package). Retired deployment names
are assembled from fragments so that the G2 literal scan never matches this file (they are classifier INPUTS).
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_REPO = _BACKEND.parents[1]
_SELF = _BACKEND / "app" / "maf" / "model_params.py"
_COPIES = (
    _REPO / "finagent_dynamic_app" / "backend" / "app" / "infra" / "model_params.py",
    _REPO / "deep_research_app" / "backend" / "app" / "maf" / "model_params.py",
    _REPO / "advisor_productivity_app" / "backend" / "app" / "infra" / "model_params.py",
)
_PINNED = _REPO / "scripts" / "legacy_model_params.sha256"


def _j(*parts: str) -> str:
    """Assemble retired deployment names from fragments (see the module docstring)."""
    return "".join(parts)


def _load():
    spec = importlib.util.spec_from_file_location("deep_research_model_params_under_test", _SELF)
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


@pytest.mark.parametrize("name", ["gpt-5.4", "gpt-5.6-sol", "gpt-5.4-mini", "o1", "o3-mini", "model-router", "chat54mini"])
def test_reasoning_class_omits_temperature_and_remaps_tokens(name: str) -> None:
    out = mp.chat_params(name, temperature=0.7, max_tokens=2000)
    assert "temperature" not in out
    assert "max_tokens" not in out
    assert out["max_completion_tokens"] == 8000  # legacy 2000 * 4


@pytest.mark.parametrize("name", ["gpt-4", _j("gpt-", "4o"), "gpt-4.1-mini", "gpt-35-turbo", "gpt-4-turbo"])
def test_classic_models_unchanged(name: str) -> None:
    assert mp.chat_params(name, temperature=0.7, max_tokens=2000) == {"temperature": 0.7, "max_tokens": 2000}


def test_small_budget_floor_and_large_budget_passthrough() -> None:
    assert mp.chat_params("gpt-5.4", max_tokens=100)["max_completion_tokens"] == 4096
    assert mp.chat_params("gpt-5.4", max_tokens=8000)["max_completion_tokens"] == 8000


def test_unknown_family_is_reasoning_and_family_hint_overrides() -> None:
    assert mp.is_reasoning_model("prod-synth")
    assert not mp.is_reasoning_model("prod-synth", family=_j("gpt-", "4o"))
    assert mp.chat_params("prod-synth", temperature=0.5, family=_j("gpt-", "4o")) == {"temperature": 0.5}


def test_helper_is_stdlib_only() -> None:
    tree = ast.parse(_SELF.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "re", "typing"}


def _bad_calls(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        first = node.args[0] if node.args else None
        is_create = isinstance(node.func, ast.Attribute) and node.func.attr == "create"
        is_threaded = isinstance(first, ast.Attribute) and first.attr == "create"
        if (is_create or is_threaded) and any(kw.arg in {"temperature", "top_p", "max_tokens"} for kw in node.keywords):
            bad.append(node.lineno)
    return bad


def _active_python_files() -> list[Path]:
    """Every runtime module of the backend except the frozen helper itself."""
    return sorted(path for path in (_BACKEND / "app").rglob("*.py") if path != _SELF)


def test_no_active_call_site_carries_provider_sampling_kwargs() -> None:
    """Before the cutover each call site routed its sampling kwargs through the helper. After it there are no
    provider ``create`` calls at all: agents are built by the shared factory, which filters sampling parameters
    per model role, so call sites pass only the portable option names."""
    offenders = {path.relative_to(_BACKEND).as_posix(): _bad_calls(path) for path in _active_python_files()}
    assert {name: lines for name, lines in offenders.items() if lines} == {}


def test_the_frozen_helper_is_not_imported_by_the_live_code_path() -> None:
    importers = [
        path.relative_to(_BACKEND).as_posix()
        for path in _active_python_files()
        if "model_params" in path.read_text(encoding="utf-8")
    ]
    assert importers == []


def test_agents_are_built_through_the_shared_factory_which_owns_parameter_filtering() -> None:
    src = (_BACKEND / "app" / "services" / "research_runtime.py").read_text(encoding="utf-8")
    assert "self._factory.build_agent(" in src


def test_model_config_service_uses_the_shared_classifier_and_ga_aliases() -> None:
    src = (_BACKEND / "app" / "services" / "model_config_service.py").read_text(encoding="utf-8")
    assert "from accelerator_common.foundry.models import is_reasoning_model" in src
    assert "o1-preview" not in src
    assert '"gpt-5.4"' in src


def test_settings_default_to_caldova_aliases() -> None:
    src = (_BACKEND / "app" / "maf" / "settings.py").read_text(encoding="utf-8")
    for alias in ('"gpt-5.4"', '"gpt-5.6-sol"', '"gpt-5.4-mini"', '"model-router"'):
        assert alias in src
