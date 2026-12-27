"""Gate G2 (P02-T03) source-level checks for ``deep_research_app``.

SCOPE. These are static source scans plus a few structural assertions: a regression guard for the *literal*
part of gate G2 only. They are NOT G2 evidence on their own, and a passing run does not close P02. G2
additionally needs the deploy-script image build (P02-T06), the live AIProjectClient-through-APIM test, the
per-app regression proof against the P00-T05 baseline, ``pip check`` and the dual-read verification against
the real Cosmos data.

The banned literals are assembled from fragments so that this file never contains them itself. Failure
messages report the matched literal and its location only, never the surrounding line, so a local file that
holds a real value can never be echoed into a CI log.

Documented exclusions (all deliberate, none silent):

* ``node_modules`` / ``dist`` / caches / binary files - generated or non-text content.
* A local, untracked ``.env`` is never read (it may hold real values); ``.env.example`` IS scanned.
* There is NO literal-level waiver for Deep Research: the retained rollback artifact
  ``backend/constraints-legacy.txt`` (frozen pre-GA package pins, kept for rollback until P06 / gate G6)
  contains none of the banned literals, so it is scanned like every other file.

Recorded policy tension (not decided here): the plan's G2 removal list names ``model_params.py`` helpers,
while ``scripts/legacy_model_params.sha256`` pins ``backend/app/maf/model_params.py`` byte-for-byte across the
three legacy apps. The module is retained, frozen and unused by live code; ``test_model_params_deep_research``
proves both. The G2 closer must decide between deleting all three copies together with the hash file, or
keeping them.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional

import pytest

APP_ROOT = Path(__file__).resolve().parents[2]  # deep_research_app
_SKIP_DIRS = {
    "node_modules",
    "__pycache__",
    "dist",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
_SKIP_SUFFIXES = {".pyc", ".pdf", ".png", ".jpg", ".ico", ".log", ".lock"}


def _j(*parts: str) -> str:
    return "".join(parts)


BANNED_SYMBOLS = [
    _j("Chat", "Agent"),
    _j("Chat", "Message"),
    _j("Agent", "Thread"),
    _j("AgentRun", "Response"),
    _j("AzureAI", "Client"),
    _j("AzureAIAgent", "Client"),
    _j("AzureOpenAIChat", "Client"),
    _j("setup_", "observability"),
    _j("WorkflowOutput", "Event"),
    _j("set_start_", "executor"),
    _j(r"\.run_", r"stream\("),
    _j("@ai_", "function"),
    _j("HostedMCP", "Tool"),
    _j("APIMHeader", "Injector"),
    _j(r"azure\.ai\.", "agents"),
    _j(r"azure\.ai\.", "inference"),
]
_SUBSCRIPTION_KEY_HEADER = _j("Ocp-Apim-Subscription", "-Key")
BANNED_SECRETS_AND_MODELS = [
    _j("ClientSecret", "Credential"),
    _j("AZURE_OPENAI_API", "_KEY"),
    _j("AZURE_OPENAI_", "KEY"),
    _j("AzureKey", "Credential"),
    _j("from_connection", "_string"),
    _SUBSCRIPTION_KEY_HEADER,
    _j("chat", "o1"),
    _j("chat", "4o"),
    _j("chat", "41mini"),
    _j("gpt-", "4o"),
    _j("2024-08-01", "-preview"),
]

# Rollback evidence that may keep a banned literal until P06. Path prefix -> tolerated literals. EMPTY for
# Deep Research: the retained rollback artifacts hold no banned literal, so nothing is waived.
_ROLLBACK_EXEMPTIONS: Dict[str, FrozenSet[str]] = {}


def _files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() in _SKIP_SUFFIXES or path.name == ".env":
            continue  # a local, untracked ``.env`` is never read (it may hold real values)
        parts = path.relative_to(root).parts
        if any(part in _SKIP_DIRS or part.startswith(".venv") for part in parts):
            continue
        yield path


def _exempt_literals(relative: str, exemptions: Dict[str, FrozenSet[str]]) -> FrozenSet[str]:
    exempt: set = set()
    for prefix, literals in exemptions.items():
        if relative.startswith(prefix):
            exempt |= literals
    return frozenset(exempt)


def _scan(
    patterns: List[str],
    root: Path = APP_ROOT,
    exemptions: Optional[Dict[str, FrozenSet[str]]] = None,
) -> List[str]:
    exemptions = _ROLLBACK_EXEMPTIONS if exemptions is None else exemptions
    hits: List[str] = []
    for path in _files(root):
        relative = path.relative_to(root).as_posix()
        exempt = _exempt_literals(relative, exemptions)
        active = [pattern for pattern in patterns if pattern not in exempt]
        if not active:
            continue
        regex = re.compile("|".join(f"(?:{pattern})" for pattern in active))
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            match = regex.search(line)
            if match:
                hits.append(f"{relative}:{number}: {match.group(0)}")
    return hits


def _python_files(*relative_dirs: str):
    for relative in relative_dirs:
        for path in _files(APP_ROOT / relative):
            if path.suffix == ".py":
                yield path


def test_g2_no_banned_pre_ga_symbols_in_deep_research():
    assert _scan(BANNED_SYMBOLS) == []


def test_g2_no_banned_secret_or_retired_model_literals_in_deep_research():
    assert _scan(BANNED_SECRETS_AND_MODELS) == []


def test_scanner_can_fail_and_an_exemption_is_path_and_literal_specific(tmp_path):
    """The scan is only worth anything if it demonstrably fails on a planted violation."""

    def write(relative: str, text: str) -> None:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    write("backend/app/runtime.py", f"agent = {_j('Chat', 'Agent')}()\n")
    write("backend/app/models.py", f'MODEL = "{_j("gpt-", "4o")}"\n')
    write(
        "backend/rollback/setup.ps1",
        f'header = "{_SUBSCRIPTION_KEY_HEADER}"\nmodel = "{_j("chat", "4o")}"\n',
    )
    write("backend/app/header.py", f'HEADER = "{_SUBSCRIPTION_KEY_HEADER}"\n')
    write("frontend/node_modules/x.js", f"{_j('Chat', 'Agent')}\n")
    write(".env", f"{_j('AZURE_OPENAI_API', '_KEY')}=never-read\n")
    write(
        "backend/app/leak.py",
        f'K = "{_j("AZURE_OPENAI_API", "_KEY")}=super-secret-sentinel"\n',
    )

    symbols = _scan(BANNED_SYMBOLS, tmp_path, exemptions={})
    assert [hit.split(":")[0] for hit in symbols] == ["backend/app/runtime.py"]

    waiver = {"backend/rollback/": frozenset({_SUBSCRIPTION_KEY_HEADER})}
    secrets = _scan(BANNED_SECRETS_AND_MODELS, tmp_path, exemptions=waiver)
    located = sorted(hit.rsplit(": ", 1)[0] for hit in secrets)
    assert located == [
        "backend/app/header.py:1",  # the exemption is path-specific
        "backend/app/leak.py:1",
        "backend/app/models.py:1",
        "backend/rollback/setup.ps1:2",  # another banned literal in the exempt directory is still caught
    ]
    # The report names the literal and the place, never the surrounding line, and never reads a local .env.
    assert "super-secret-sentinel" not in "\n".join(secrets)
    assert not any(hit.startswith(".env") for hit in secrets)


def test_no_literal_waiver_is_in_force():
    assert _ROLLBACK_EXEMPTIONS == {}


def test_rollback_evidence_is_retained_until_p06():
    """Plan: keep rollback evidence until G6. P06 removes these and this test together."""
    assert (APP_ROOT / "backend" / "constraints-legacy.txt").is_file()
    assert (APP_ROOT / "backend" / "app" / "maf" / "model_params.py").is_file()  # SHA-pinned; see the docstring


def test_duplicated_infrastructure_and_the_second_engine_are_gone():
    removed = {
        "cosmos_memory.py",
        "auth_utils.py",
        "sample_user.py",
        "azure_openai_deployment_service.py",
        "mcp_client.py",
        "engine.py",  # app/maf/workflows/engine.py: the declarative YAML execution engine
        "deep_research.yaml",
    }
    assert [str(p.relative_to(APP_ROOT)) for p in _files(APP_ROOT) if p.name in removed] == []
    assert [str(p.relative_to(APP_ROOT)) for p in _files(APP_ROOT) if p.suffix in {".yaml", ".yml"}] == []


def test_backend_requirements_use_the_shared_ga_foundation():
    text = (APP_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert "../../accelerator_common" in lines
    retired = (
        "agent-framework",
        _j("agent-framework-", "azure-ai"),
        "azure-ai-agents",
        "azure-ai-inference",
        "azure-mgmt-cognitiveservices",
        "tavily-python",
        "PyYAML",
        "pyyaml",
    )
    for banned in retired:
        assert not any(re.match(rf"^{re.escape(banned)}(?![\w-])", ln) for ln in lines), banned
    # Reuse the common dependencies: no second copy of the foundation packages and no conflicting transport pin.
    assert not any(re.match(r"^(openai|azure-identity|azure-cosmos|azure-ai-projects)(?![\w-])", ln) for ln in lines)
    assert not any(re.match(r"^requests==", ln) for ln in lines)
    # Document Intelligence (PDF), Blob Storage (uploads) and the async transport are declared by the app itself.
    for declared in ("azure-storage-blob", "azure-ai-documentintelligence", "python-docx", "httpx", "aiohttp"):
        assert any(re.match(rf"^{re.escape(declared)}(?![\w-])", ln) for ln in lines), declared


def test_active_code_has_no_raw_model_client_management_sdk_or_container_creation():
    patterns = re.compile(
        r"\bAzureOpenAI\b|\bAsyncAzureOpenAI\b|azure\.mgmt\.|\bcreate_container(?:_if_not_exists)?\b"
        r"|\bcreate_database(?:_if_not_exists)?\b|\bDefaultAzureCredential\b|\bClientSecret"
    )
    hits = []
    for path in _python_files("backend/app", "examples"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            match = patterns.search(line)
            if match:
                hits.append(f"{path.relative_to(APP_ROOT).as_posix()}:{number}: {match.group(0)}")
    assert hits == []


# The only secret-bearing setting the keyless app still accepts: the optional web-search key, which is a Key
# Vault reference in a deployment. Adding a new one must be a deliberate, reviewed change to this set.
_EXPECTED_SECRET_BEARING_ALIASES = {"TAVILY_API_KEY"}


def _aliases() -> set:
    from app.maf.settings import Settings

    aliases: set = set()
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias or field.alias or name
        choices = getattr(alias, "choices", None)
        for item in choices if choices is not None else [alias]:
            aliases.add(str(item).upper())
    return aliases


def test_settings_accept_no_model_database_or_storage_account_credentials():
    from app.maf.settings import Settings

    secret_bearing = {a for a in _aliases() if re.search(r"(KEY|SECRET|PASSWORD|CONNECTION_STRING|SAS)$", a)}
    assert secret_bearing == _EXPECTED_SECRET_BEARING_ALIASES
    assert not hasattr(Settings, _j("AZURE_OPENAI_API", "_KEY").lower())


@pytest.mark.parametrize(
    "variable",
    [
        _j("AZURE_OPENAI_API", "_KEY"),
        "COSMOSDB_KEY",
        "AZURE_CLIENT_SECRET",
        "AZURE_DOCUMENT_INTELLIGENCE_KEY",
        "AZURE_STORAGE_CONNECTION_STRING",
    ],
)
def test_a_leaked_credential_variable_is_ignored_not_parsed(monkeypatch, variable):
    from app.maf.settings import Settings

    sentinel = "sentinel-value-must-not-appear"
    monkeypatch.setenv(variable, sentinel)
    settings = Settings(_env_file=None)
    assert sentinel not in json.dumps(settings.model_dump(), default=str)
