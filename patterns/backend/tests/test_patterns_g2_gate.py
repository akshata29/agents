"""Gate G2 (P02-T01): ``patterns/`` carries no pre-GA MAF symbols and no key/secret/legacy-model strings.

The banned literals are assembled from fragments so this file itself never contains them.
"""

from __future__ import annotations

import re
from pathlib import Path

PATTERNS_ROOT = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {"node_modules", "__pycache__", "dist", ".venv", "venv", ".pytest_cache"}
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
BANNED_SECRETS_AND_MODELS = [
    _j("ClientSecret", "Credential"),
    _j("AZURE_OPENAI_API", "_KEY"),
    _j("AZURE_OPENAI_", "KEY"),
    _j("AzureKey", "Credential"),
    _j("from_connection", "_string"),
    _j("Ocp-Apim-Subscription", "-Key"),
    _j("chat", "o1"),
    _j("chat", "4o"),
    _j("chat", "41mini"),
    _j("gpt-", "4o"),
    _j("2024-08-01", "-preview"),
]


def _files():
    for path in PATTERNS_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() in _SKIP_SUFFIXES:
            continue
        if any(part in _SKIP_DIRS for part in path.relative_to(PATTERNS_ROOT).parts):
            continue
        yield path


def _scan(patterns):
    regex = re.compile("|".join(f"(?:{p})" for p in patterns))
    hits = []
    for path in _files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append(f"{path.relative_to(PATTERNS_ROOT)}:{number}: {line.strip()[:100]}")
    return hits


def test_g2_no_legacy_maf_symbols_in_patterns():
    assert _scan(BANNED_SYMBOLS) == []


def test_g2_no_secrets_or_retired_models_in_patterns():
    assert _scan(BANNED_SECRETS_AND_MODELS) == []


def test_duplicated_infrastructure_modules_are_gone():
    backend = PATTERNS_ROOT / "backend"
    for relative in ("persistence/cosmos_memory.py", "auth/auth_utils.py", "auth/sample_user.py", "constraints-legacy.txt"):
        assert not (backend / relative).exists(), relative


def test_requirements_are_ga_and_use_accelerator_common():
    text = (PATTERNS_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert "../../accelerator_common" in lines
    for banned in ("agent-framework", "agent-framework-azure-ai", "azure-ai-agents", "azure-ai-inference", "streamlit", "plotly"):
        assert not any(re.match(rf"^{re.escape(banned)}(?![\w-])", ln) for ln in lines), banned


def test_dockerfile_builds_from_repo_root_and_installs_common():
    text = (PATTERNS_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY accelerator_common /app/accelerator_common" in text
    assert "COPY patterns/backend/requirements.txt" in text
