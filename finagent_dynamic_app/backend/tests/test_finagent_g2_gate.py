"""Gate G2 (P02-T02) source-level checks for ``finagent_dynamic_app``.

SCOPE. These are static source scans plus a few structural assertions: a regression guard for the
*literal* part of gate G2 only. They are NOT G2 evidence on their own. G2 additionally needs the
deploy-script image builds (P02-T06), the S-23 ``AIProjectClient``-through-APIM test, the per-app
regression proof against the P00-T05 baseline, ``pip check`` and live legacy dual-read verification.

The banned literals are assembled from fragments so that this file never contains them itself.
Failure messages report the matched literal and its location only, never the surrounding line, so a
local file that holds a real value can never be echoed into a CI log.

Documented exclusions (all deliberate, none silent):

* ``backend_dotnet/`` - the C# backend is excluded from the Python migration by the plan.
* ``backend/apim/`` - rollback evidence the plan keeps until P06 / gate G6 ("Keep them until G6 passes
  so APIM and telemetry can be reverted"). Only the APIM subscription-key *header name* is tolerated
  there, per path AND per literal: every other banned literal is still rejected in that directory.
  This is a recorded requirement conflict (gate G2 lists the header name as a zero-match literal while
  P06 owns the removal of these artifacts), not a waiver: the G2 closer must decide.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[2]  # finagent_dynamic_app
_SKIP_DIRS = {
    "node_modules",
    "__pycache__",
    "dist",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "backend_dotnet",  # plan-excluded C# backend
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

# Rollback evidence kept until P06 (see module docstring). Path prefix -> tolerated literals.
_ROLLBACK_EXEMPTIONS: dict[str, frozenset[str]] = {
    "backend/apim/": frozenset({_SUBSCRIPTION_KEY_HEADER}),
}


def _files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() in _SKIP_SUFFIXES or path.name == ".env":
            continue  # a local, untracked ``.env`` is never read (it may hold real values)
        parts = path.relative_to(root).parts
        if any(part in _SKIP_DIRS or part.startswith(".venv") for part in parts):
            continue
        yield path


def _exempt_literals(relative: str) -> frozenset[str]:
    exempt: set[str] = set()
    for prefix, literals in _ROLLBACK_EXEMPTIONS.items():
        if relative.startswith(prefix):
            exempt |= literals
    return frozenset(exempt)


def _scan(patterns: list[str], root: Path = APP_ROOT) -> list[str]:
    hits: list[str] = []
    for path in _files(root):
        relative = path.relative_to(root).as_posix()
        exempt = _exempt_literals(relative)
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


def test_g2_no_banned_pre_ga_symbols_in_finagent():
    assert _scan(BANNED_SYMBOLS) == []


def test_g2_no_banned_secret_or_retired_model_literals_in_finagent():
    assert _scan(BANNED_SECRETS_AND_MODELS) == []


def test_scanner_can_fail_and_the_exemption_is_path_and_literal_specific(tmp_path):
    """The scan is only worth anything if it demonstrably fails on a planted violation."""

    def write(relative: str, text: str) -> None:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    write("backend/app/runtime.py", f"agent = {_j('Chat', 'Agent')}()\n")
    write("backend/app/models.py", f'MODEL = "{_j("gpt-", "4o")}"\n')
    write(
        "backend/apim/setup.ps1",
        f'header = "{_SUBSCRIPTION_KEY_HEADER}"\nmodel = "{_j("chat", "4o")}"\n',
    )
    write("backend/app/header.py", f'HEADER = "{_SUBSCRIPTION_KEY_HEADER}"\n')
    write("backend_dotnet/Program.cs", f"var c = new {_j('ClientSecret', 'Credential')}();\n")
    write("frontend/node_modules/x.js", f"{_j('Chat', 'Agent')}\n")
    write(
        "backend/app/leak.py",
        f'K = "{_j("AZURE_OPENAI_API", "_KEY")}=super-secret-sentinel"\n',
    )

    symbols = _scan(BANNED_SYMBOLS, tmp_path)
    assert [hit.split(":")[0] for hit in symbols] == ["backend/app/runtime.py"]

    secrets = _scan(BANNED_SECRETS_AND_MODELS, tmp_path)
    located = sorted(hit.rsplit(": ", 1)[0] for hit in secrets)
    assert located == [
        "backend/apim/setup.ps1:2",  # another banned literal in the exempt directory is still caught
        "backend/app/header.py:1",  # the exemption is path-specific
        "backend/app/leak.py:1",
        "backend/app/models.py:1",
    ]
    # The report names the literal and the place, never the surrounding line.
    assert "super-secret-sentinel" not in "\n".join(secrets)


def test_rollback_exemption_is_exactly_the_one_documented_path_and_literal():
    assert _ROLLBACK_EXEMPTIONS == {"backend/apim/": frozenset({_SUBSCRIPTION_KEY_HEADER})}


def test_rollback_evidence_is_retained_until_p06():
    """Plan: keep until G6 so APIM and telemetry can be reverted. P06 removes these and this test together."""
    assert (APP_ROOT / "backend" / "apim" / "setup_apim.ps1").is_file()
    assert (APP_ROOT / "backend" / "constraints-legacy.txt").is_file()


def test_duplicated_infrastructure_modules_are_gone():
    removed = {"cosmos_memory.py", "memory_store_base.py", "auth_utils.py", "telemetry.py"}
    assert [str(p.relative_to(APP_ROOT)) for p in _files(APP_ROOT) if p.name in removed] == []


def test_backend_requirements_use_the_ga_foundation_and_declare_the_mcp_runtime_dependency():
    text = (APP_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert "../../accelerator_common" in lines
    for banned in ("agent-framework", _j("agent-framework-", "azure-ai"), "azure-ai-agents", "azure-ai-inference"):
        assert not any(re.match(rf"^{re.escape(banned)}(?![\w-])", ln) for ln in lines), banned
    # GA MCPStreamableHTTPTool.connect() imports tenacity but agent-framework-core only declares it
    # under its [all] extra (P02-T02 finding), so the app manifest must declare it itself.
    assert any(re.match(r"^tenacity(?![\w-])", ln) for ln in lines)


# Secret-bearing settings the app still accepts after the keyless cutover. Every one is a data-provider,
# monitoring or channel credential - never a model, database or storage-account key. Adding a new one must
# be a deliberate, reviewed change to this set AND to ``Settings.model_dump_safe``.
_EXPECTED_SECRET_BEARING_ALIASES = {
    "FMP_API_KEY",
    "SEC_API_KEY",
    "APPLICATIONINSIGHTS_CONNECTION_STRING",
    "M365_CLIENT_SECRET",
    "M365_BOT_PASSWORD",
    "IQ_PRINCIPAL_HMAC_SECRET",
    "MCP_API_KEY",
}


def _secret_bearing_aliases() -> set[str]:
    from app.infra.settings import Settings

    aliases = {(field.alias or name).upper() for name, field in Settings.model_fields.items()}
    return {a for a in aliases if re.search(r"(KEY|SECRET|PASSWORD|CONNECTION_STRING)$", a)}


def test_settings_accept_no_model_database_or_storage_account_credentials():
    from app.infra.settings import Settings

    assert _secret_bearing_aliases() == _EXPECTED_SECRET_BEARING_ALIASES
    assert not hasattr(Settings, _j("AZURE_OPENAI_API", "_KEY"))


def test_every_secret_bearing_setting_is_redacted_in_the_safe_dump(monkeypatch):
    from app.infra.settings import Settings

    sentinel = "sentinel-value-must-not-appear"
    for alias in _EXPECTED_SECRET_BEARING_ALIASES:
        monkeypatch.setenv(alias, f"{sentinel}-{alias}")
    safe = Settings(_env_file=None).model_dump_safe()
    assert sentinel not in json.dumps(safe, default=str)
    redacted = {name for name, value in safe.items() if value == "***REDACTED***"}
    assert len(redacted) == len(_EXPECTED_SECRET_BEARING_ALIASES)
