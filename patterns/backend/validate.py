"""
Live validation script for the patterns backend (GA Microsoft Agent Framework).

Checks, in order:
1. GA surface   - the ``agent_framework`` / ``agent_framework.orchestrations`` symbols the patterns use exist
                  (and none of the removed pre-GA symbols are importable names the code still relies on).
2. Configuration - keyless model access is configured (APIM gateway or Foundry project) - no API keys are read.
3. Agent         - a GA ``Agent`` built by ``AgentFactory`` answers a real request on the live endpoint.
4. Patterns      - the Sequential and Concurrent patterns run end-to-end against the live endpoint.

There are no mocks or canned replies: every check that talks to a model talks to the real endpoint, and a
failure is reported as a failure (non-zero exit code).

Usage (from patterns/backend, after ``az login``):
    set APIM_GATEWAY_URL=https://<apim>.azure-api.net
    set APIM_AUDIENCE_SCOPE=<gateway-app-id>/.default
    set AZURE_TENANT_ID=<tenant-id>
    python validate.py
"""

import asyncio
import importlib
import sys
from pathlib import Path
from typing import List, Tuple

# Add backend directory to path
backend_dir = Path(__file__).parent
sys.path.insert(0, str(backend_dir))

# Windows consoles/pipes default to a legacy code page; the report uses emoji.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

GA_SURFACE: List[Tuple[str, str]] = [
    ("agent_framework", "Agent"),
    ("agent_framework", "Message"),
    ("agent_framework", "AgentSession"),
    ("agent_framework", "AgentResponse"),
    ("agent_framework", "AgentResponseUpdate"),
    ("agent_framework", "WorkflowBuilder"),
    ("agent_framework", "WorkflowEvent"),
    ("agent_framework", "AgentMiddleware"),
    ("agent_framework", "AgentContext"),
    ("agent_framework", "FunctionInvocationContext"),
    ("agent_framework", "MCPStreamableHTTPTool"),
    ("agent_framework", "tool"),
    ("agent_framework.openai", "OpenAIChatClient"),
    ("agent_framework.foundry", "FoundryChatClient"),
    ("agent_framework.orchestrations", "SequentialBuilder"),
    ("agent_framework.orchestrations", "ConcurrentBuilder"),
    ("agent_framework.orchestrations", "GroupChatBuilder"),
    ("agent_framework.orchestrations", "HandoffBuilder"),
    ("agent_framework.orchestrations", "MagenticBuilder"),
]


def _report(ok: bool, message: str) -> bool:
    print(("✅ " if ok else "❌ ") + message)
    return ok


async def test_ga_surface() -> bool:
    """The GA symbols used by the patterns are importable."""
    print("Testing GA Agent Framework surface...")
    missing = []
    for module_name, symbol in GA_SURFACE:
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            missing.append(f"{module_name} ({exc})")
            continue
        if not hasattr(module, symbol):
            missing.append(f"{module_name}.{symbol}")
    try:
        import importlib.metadata as md

        version = md.version("agent-framework-core")
    except Exception:
        version = "unknown"
    if missing:
        return _report(False, f"Missing GA symbols (agent-framework-core {version}): {', '.join(missing)}")
    return _report(True, f"All {len(GA_SURFACE)} GA symbols present (agent-framework-core {version})")


async def test_configuration() -> bool:
    """Keyless model access is configured."""
    print("\nTesting configuration...")
    from accelerator_common.identity import detect_secret_env
    from accelerator_common.settings import get_settings

    settings = get_settings()
    if settings.apim_gateway_url:
        try:
            from accelerator_common.foundry import resolve_apim_audience_scope

            scope = resolve_apim_audience_scope(settings.apim_audience_scope, settings.apim_gateway_audience)
        except ValueError as exc:
            return _report(False, f"APIM gateway configured without an audience scope: {exc}")
        ok = _report(True, f"APIM gateway configured: {settings.apim_gateway_url} (scope {scope})")
    elif settings.foundry_project_endpoint:
        ok = _report(True, f"Foundry project endpoint configured: {settings.foundry_project_endpoint}")
    else:
        return _report(False, "Set APIM_GATEWAY_URL (+ APIM_AUDIENCE_SCOPE) or AZURE_AI_PROJECT_ENDPOINT")
    secrets = detect_secret_env()
    if secrets:
        print(f"⚠️  Secret-class variables are set and will be IGNORED (keyless only): {', '.join(secrets)}")
    return ok


async def test_agent_framework() -> bool:
    """A GA Agent answers a real request."""
    print("\nTesting a live GA Agent run...")
    try:
        from common.agents import AgentFactory

        factory = AgentFactory()
        agent = factory.create_planner_agent()
        response = await agent.run("Reply with the single word: ready")
        text = (response.text or "").strip()
        return _report(bool(text), f"Agent ({factory.model}) replied: {text[:60]!r}")
    except Exception as exc:
        return _report(False, f"Agent run failed: {type(exc).__name__}: {exc}")


async def test_sequential() -> bool:
    """Sequential pattern end-to-end."""
    print("\nTesting Sequential Pattern...")
    try:
        from sequential.sequential import run_sequential_orchestration

        records = await run_sequential_orchestration("Create a brief business plan for a coffee shop.")
        agents = [r["agent"] for r in records]
        ok = len(records) == 4 and all(r["output"].strip() for r in records)
        return _report(ok, f"Sequential pattern produced {len(records)} agent outputs: {agents}")
    except Exception as exc:
        return _report(False, f"Sequential pattern failed: {type(exc).__name__}: {exc}")


async def test_concurrent() -> bool:
    """Concurrent pattern end-to-end."""
    print("\nTesting Concurrent Pattern...")
    try:
        from concurrent_pattern.concurrent import run_concurrent_orchestration

        records = await run_concurrent_orchestration("Analyze the pros and cons of remote work.")
        agents = sorted(r["agent"] for r in records)
        ok = agents == ["ProsCons", "RiskAssessor", "Summarizer"] and all(r["output"].strip() for r in records)
        return _report(ok, f"Concurrent pattern produced outputs from {agents}")
    except Exception as exc:
        return _report(False, f"Concurrent pattern failed: {type(exc).__name__}: {exc}")


async def main() -> bool:
    """Main validation function."""
    print("🧪 Agent Patterns Backend Validation (GA Agent Framework)")
    print("=" * 50)

    from dotenv import load_dotenv

    env_file = backend_dir / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)
        print(f"✅ Loaded environment from: {env_file}")

    results = [await test_ga_surface(), await test_configuration()]
    if all(results):
        # Live checks only make sense with a valid surface + configuration
        results.append(await test_agent_framework())
        results.append(await test_sequential())
        results.append(await test_concurrent())
    else:
        print("\n⏭️  Skipping live checks until the surface and configuration checks pass.")
        results.extend([False, False, False])

    print("\n" + "=" * 50)
    print("📊 Validation Summary")
    print("=" * 50)
    passed = sum(1 for result in results if result is True)
    total = len(results)
    if passed == total:
        print(f"✅ All {total} checks passed! Backend is ready.")
        print("\nYou can now start the full application with:")
        print("  python api.py")
    else:
        print(f"❌ {total - passed} out of {total} checks failed.")
        print("\nPlease fix the issues above before starting the application.")
    return passed == total


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1)
