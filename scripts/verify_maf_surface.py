#!/usr/bin/env python
"""Record the ACTUAL installed Microsoft Agent Framework / Foundry / MCP / M365 surface.

Run inside the environment being probed:

    .venv-maf128\\Scripts\\python scripts\\verify_maf_surface.py --out docs\\architecture\\verified-surface-2026-12.json
    .venv-legacy\\Scripts\\python scripts\\verify_maf_surface.py --legacy

The probe records observed facts - it does not assume them. A symbol that cannot be imported
is a recorded fact (``missing`` / ``not_installed_base``), not a failure, UNLESS it is on the
REQUIRED list for the mode (exit code 1). No network calls are made and no credentials are used.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import platform
import sys
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------------------
# Specs
# --------------------------------------------------------------------------------------

REQUIRED_MAF128 = [
    "agent_framework:Agent",
    "agent_framework:AgentSession",
    "agent_framework:Message",
    "agent_framework:WorkflowBuilder",
    "agent_framework:WorkflowEvent",
    "agent_framework:tool",
    "agent_framework:MCPStreamableHTTPTool",
    "agent_framework.foundry",
    "agent_framework.orchestrations",
    "agent_framework.observability",
]

# Symbols recorded as facts; absence is not a failure.
OPEN_MAF128 = [
    # Foundry
    "agent_framework.foundry:FoundryChatClient",
    "agent_framework.foundry:FoundryAgent",
    "agent_framework.foundry:FoundryToolbox",
    "agent_framework.foundry:FoundryCheckpointStore",
    "agent_framework.foundry:FoundryAgentSessionStore",
    "agent_framework.foundry:FoundryFunctionApprovalStore",
    "agent_framework.foundry:FoundryMemoryProvider",
    "agent_framework.foundry:FoundryEvals",
    "agent_framework.foundry:evaluate_foundry_target",
    "agent_framework.foundry:evaluate_traces",
    "agent_framework.foundry:ResponsesHostServer",
    "agent_framework.foundry:InvocationsHostServer",
    "agent_framework.foundry_hosting_responses:ResponsesHostServer",
    "agent_framework_foundry_hosting:ResponsesHostServer",
    "agent_framework.foundry_hosting:ResponsesHostServer",
    # Core agent / session / middleware
    "agent_framework:AgentMiddleware",
    "agent_framework:AgentContext",
    "agent_framework:FunctionInvocationContext",
    "agent_framework:ChatContext",
    "agent_framework:FunctionMiddleware",
    "agent_framework:ChatMiddleware",
    "agent_framework:AgentRunContext",
    "agent_framework:AgentResponse",
    "agent_framework:AgentResponseUpdate",
    "agent_framework:Content",
    "agent_framework:ContextProvider",
    "agent_framework:HistoryProvider",
    "agent_framework:SessionContext",
    "agent_framework:ToolApprovalMiddleware",
    # Workflow / HITL / checkpoint
    "agent_framework:Executor",
    "agent_framework:WorkflowContext",
    "agent_framework:handler",
    "agent_framework:response_handler",
    "agent_framework:CheckpointStorage",
    "agent_framework:InMemoryCheckpointStorage",
    "agent_framework:FileCheckpointStorage",
    # Orchestrations
    "agent_framework.orchestrations:SequentialBuilder",
    "agent_framework.orchestrations:ConcurrentBuilder",
    "agent_framework.orchestrations:MagenticBuilder",
    "agent_framework.orchestrations:HandoffBuilder",
    "agent_framework.orchestrations:GroupChatBuilder",
    # Observability
    "agent_framework.observability:configure_otel_providers",
    "agent_framework.observability:enable_instrumentation",
    "agent_framework.observability:enable_sensitive_telemetry",
    "agent_framework.observability:disable_instrumentation",
    "agent_framework.observability:get_tracer",
    "agent_framework.observability:get_meter",
    "agent_framework.observability:create_resource",
    "agent_framework.observability:create_metric_views",
    "agent_framework.observability:setup_observability",  # pre-GA name; expected missing
    # MCP
    "agent_framework:MCPStdioTool",
    "agent_framework:MCPWebsocketTool",
    # Azure SDKs
    "azure.ai.projects:AIProjectClient",
    "azure.ai.projects.aio:AIProjectClient",
    "azure.monitor.opentelemetry:configure_azure_monitor",
    "azure.identity:DefaultAzureCredential",
    "azure.identity.aio:DefaultAzureCredential",
    "azure.cosmos.aio:CosmosClient",
    "mcp:ClientSession",
    "mcp.client.streamable_http:streamable_http_client",
    "mcp.client.streamable_http:streamablehttp_client",
    "openai:AsyncOpenAI",
    "openai:AsyncAzureOpenAI",
    # Foundry IQ (azure-search-documents, extra foundry-iq)
    "azure.search.documents.knowledgebases:KnowledgeBaseRetrievalClient",
    "azure.search.documents.knowledgebases.aio:KnowledgeBaseRetrievalClient",
    "azure.search.documents.indexes:SearchIndexClient",
    # Evaluation (extra eval)
    "azure.ai.evaluation:GroundednessEvaluator",
    "azure.ai.evaluation:RelevanceEvaluator",
    "azure.ai.evaluation:CoherenceEvaluator",
    "azure.ai.evaluation:FluencyEvaluator",
    "azure.ai.evaluation:SimilarityEvaluator",
    "azure.ai.evaluation:RetrievalEvaluator",
    "azure.ai.evaluation:ResponseCompletenessEvaluator",
    "azure.ai.evaluation:IntentResolutionEvaluator",
    "azure.ai.evaluation:ToolCallAccuracyEvaluator",
    "azure.ai.evaluation:TaskAdherenceEvaluator",
    "azure.ai.evaluation:ContentSafetyEvaluator",
    "azure.ai.evaluation:ProtectedMaterialEvaluator",
    "azure.ai.evaluation:IndirectAttackEvaluator",
    "azure.ai.evaluation:evaluate",
    "azure.ai.evaluation.red_team:RedTeam",
    # Microsoft 365 Agents SDK (extra m365)
    "microsoft_agents.hosting.core:Storage",
    "microsoft_agents.hosting.core:MemoryStorage",
    "microsoft_agents.hosting.core:Authorization",
    "microsoft_agents.hosting.core:AgentApplication",
    "microsoft_agents.hosting.core:TurnContext",
    "microsoft_agents.hosting.core:TurnState",
    "microsoft_agents.hosting.core:StreamingResponse",
    "microsoft_agents.hosting.core.app.streaming:StreamingResponse",
    "microsoft_agents.hosting.aiohttp:CloudAdapter",
    "microsoft_agents.hosting.aiohttp:start_agent_process",
    "microsoft_agents.hosting.aiohttp:jwt_authorization_middleware",
    "microsoft_agents.authentication.msal:MsalConnectionManager",
    "microsoft_agents.activity:load_configuration_from_env",
    "microsoft_agents.activity:Activity",
    "microsoft_agents.hosting.core:load_configuration_from_env",
    # Preview / optional extras
    "agent_framework_a2a:A2AAgent",
    "agent_framework_declarative:AgentFactory",
    "agent_framework_purview:PurviewPolicyMiddleware",
    "agent_framework_azure_ai_search:AzureAISearchContextProvider",
]

# Legacy (pre-GA) mode: the import set the four legacy apps use today.
REQUIRED_LEGACY = [
    "agent_framework:ChatAgent",
    "agent_framework:ChatMessage",
    "agent_framework:BaseAgent",
    "agent_framework:Role",
    "agent_framework:AgentRunResponse",
    "agent_framework:AgentThread",
    "agent_framework.azure:AzureAIClient",
    "agent_framework.azure:AzureAIAgentClient",
    "agent_framework.observability:get_tracer",
]
OPEN_LEGACY = [
    "agent_framework:TextContent",
    "agent_framework:AgentRunResponseUpdate",
    "agent_framework:AgentRunContext",
    "agent_framework:AgentMiddleware",
    "agent_framework:FunctionInvocationContext",
    "agent_framework:SequentialBuilder",
    "agent_framework:ConcurrentBuilder",
    "agent_framework:MagenticBuilder",
    "agent_framework:WorkflowBuilder",
    "agent_framework:WorkflowOutputEvent",
    "agent_framework.azure:AzureOpenAIChatClient",
    "agent_framework.observability:setup_observability",
    "agent_framework.observability:configure_otel_providers",
    "openai:AsyncAzureOpenAI",
    "azure.ai.projects:AIProjectClient",
    "azure.ai.projects.aio:AIProjectClient",
    "azure.ai.evaluation:evaluate",
    "azure.ai.evaluation.red_team:RedTeam",
    "microsoft_agents.hosting.core:AgentApplication",
    "microsoft_agents.hosting.aiohttp:CloudAdapter",
]

PACKAGES_OF_INTEREST = [
    "agent-framework", "agent-framework-core", "agent-framework-foundry", "agent-framework-orchestrations",
    "agent-framework-openai", "agent-framework-azure-ai", "agent-framework-a2a", "agent-framework-declarative",
    "agent-framework-purview", "agent-framework-azure-ai-search", "agent-framework-foundry-hosting",
    "azure-ai-projects", "azure-ai-agents", "azure-ai-inference", "azure-ai-evaluation", "azure-search-documents",
    "azure-identity", "azure-core", "azure-cosmos", "azure-monitor-opentelemetry",
    "azure-monitor-opentelemetry-exporter", "azure-core-tracing-opentelemetry", "openai", "mcp", "pydantic",
    "httpx", "opentelemetry-api", "opentelemetry-sdk", "structlog", "a2a-sdk",
    "microsoft-agents-hosting-core", "microsoft-agents-hosting-aiohttp", "microsoft-agents-authentication-msal",
    "microsoft-agents-activity", "azure-cognitiveservices-speech", "pyrit",
]

# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _sig(obj: Any) -> str | None:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return None


def _kind(obj: Any) -> str:
    if inspect.ismodule(obj):
        return "module"
    if inspect.isclass(obj):
        return "class"
    if inspect.iscoroutinefunction(obj):
        return "async_function"
    if inspect.isfunction(obj) or inspect.isbuiltin(obj) or inspect.ismethod(obj):
        return "function"
    if callable(obj):
        return "callable"
    return type(obj).__name__


def resolve(spec: str) -> dict[str, Any]:
    """Resolve ``module`` or ``module:attr`` and describe it. Never raises."""
    module_name, _, attr = spec.partition(":")
    rec: dict[str, Any] = {"spec": spec}
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        top = module_name.split(".")[0]
        rec.update(status="not_installed" if exc.name and exc.name.split(".")[0] == top else "import_error",
                   error=f"{type(exc).__name__}: {exc}"[:300])
        return rec
    except Exception as exc:  # noqa: BLE001 - probe records every failure
        rec.update(status="import_error", error=f"{type(exc).__name__}: {exc}"[:300])
        return rec
    if not attr:
        rec.update(status="present", kind="module", file=getattr(module, "__file__", None))
        return rec
    try:
        obj = getattr(module, attr)
    except AttributeError:
        rec.update(status="missing", error=f"module {module_name!r} has no attribute {attr!r}")
        return rec
    except Exception as exc:  # noqa: BLE001
        rec.update(status="import_error", error=f"{type(exc).__name__}: {exc}"[:300])
        return rec
    rec.update(status="present", kind=_kind(obj), defined_in=getattr(obj, "__module__", None))
    target = obj.__init__ if inspect.isclass(obj) else obj
    sig = _sig(target)
    if sig:
        rec["signature"] = sig.replace("(self, ", "(", 1).replace("(self)", "()")
    doc = inspect.getdoc(obj)
    if doc:
        rec["doc_first_line"] = doc.strip().splitlines()[0][:200]
    return rec


def dist_versions(names: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for n in names:
        try:
            out[n] = metadata.version(n)
        except metadata.PackageNotFoundError:
            out[n] = "not_installed"
    return out


def class_members(spec: str, wanted: list[str] | None = None) -> dict[str, Any]:
    """Describe public methods (and signatures) of a class."""
    module_name, _, attr = spec.partition(":")
    try:
        cls = getattr(importlib.import_module(module_name), attr)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
    members: dict[str, str | None] = {}
    for name, member in inspect.getmembers(cls):
        if name.startswith("_") and name not in ("__init__", "__call__"):
            continue
        if wanted is not None and name not in wanted:
            continue
        if callable(member):
            members[name] = _sig(member)
    return {"status": "present", "members": members}


def _has_text(module_name: str, needles: list[str]) -> dict[str, Any]:
    """Check source text of a module (and docstrings) for kwarg names - source of truth for **kwargs APIs."""
    try:
        module = importlib.import_module(module_name)
        src = inspect.getsource(module)
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
    return {"status": "present", "mentions": {n: (n in src) for n in needles}}


# --------------------------------------------------------------------------------------
# Targeted probes
# --------------------------------------------------------------------------------------


def probe_middleware() -> dict[str, Any]:
    try:
        af = importlib.import_module("agent_framework")
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": str(exc)[:200]}
    names = sorted(n for n in dir(af) if ("Middleware" in n or n.endswith("Context")) and not n.startswith("_"))
    out: dict[str, Any] = {"status": "present", "public_names": names, "contexts": {}}
    for n in ("AgentContext", "ChatContext", "FunctionInvocationContext", "AgentRunContext"):
        if hasattr(af, n):
            obj = getattr(af, n)
            fields = None
            try:
                fields = list(inspect.signature(obj.__init__).parameters)[1:]
            except (TypeError, ValueError):
                pass
            out["contexts"][n] = {"init_params": fields}
    if hasattr(af, "AgentMiddleware"):
        out["AgentMiddleware.process"] = _sig(af.AgentMiddleware.process) if hasattr(af.AgentMiddleware, "process") else None
    return out


def probe_observability() -> dict[str, Any]:
    try:
        ob = importlib.import_module("agent_framework.observability")
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": str(exc)[:200]}
    out: dict[str, Any] = {"status": "present", "functions": {}}
    for fn in ("configure_otel_providers", "enable_instrumentation", "enable_sensitive_telemetry",
               "disable_instrumentation", "get_tracer", "get_meter", "create_resource", "create_metric_views",
               "setup_observability"):
        out["functions"][fn] = _sig(getattr(ob, fn)) if hasattr(ob, fn) else "missing"
    out["env_settings_class"] = _sig(getattr(ob, "ObservabilitySettings", None)) if hasattr(ob, "ObservabilitySettings") else "missing"
    return out


def probe_azure_monitor() -> dict[str, Any]:
    try:
        mod = importlib.import_module("azure.monitor.opentelemetry")
        fn = mod.configure_azure_monitor
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
    doc = inspect.getdoc(fn) or ""
    src = ""
    try:
        import azure.monitor.opentelemetry._configure as cfg  # type: ignore

        src = inspect.getsource(cfg)
    except Exception:  # noqa: BLE001
        pass
    needles = ["views", "span_processors", "credential", "connection_string", "enable_live_metrics",
               "logger_name", "instrumentation_options", "resource", "disable_logging", "disable_tracing",
               "disable_metrics", "metric_readers", "log_record_processors", "sampling_ratio"]
    return {"status": "present", "signature": _sig(fn),
            "kwargs_documented_or_read": {n: (n in doc or n in src) for n in needles}}


def probe_ai_project_telemetry() -> dict[str, Any]:
    """Construct AIProjectClient offline (no network at construction) and read the telemetry ops signature."""
    out: dict[str, Any] = {}

    class _Cred:  # minimal sync token credential stub - never used to make a call
        def get_token(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("probe credential must not be used")

    class _ACred:
        async def get_token(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("probe credential must not be used")

        async def close(self) -> None:
            return None

    for label, modname, cred in (("sync", "azure.ai.projects", _Cred()), ("aio", "azure.ai.projects.aio", _ACred())):
        try:
            cls = importlib.import_module(modname).AIProjectClient
            client = cls(endpoint="https://probe.invalid/api/projects/probe", credential=cred)  # type: ignore[arg-type]
            tel = getattr(client, "telemetry", None)
            fn = getattr(tel, "get_application_insights_connection_string", None) if tel is not None else None
            out[label] = {
                "has_telemetry_property": tel is not None,
                "telemetry_type": type(tel).__name__ if tel is not None else None,
                "get_application_insights_connection_string": _sig(fn) if fn else "missing",
                "is_coroutine": inspect.iscoroutinefunction(fn) if fn else None,
                "client_attrs": sorted(a for a in dir(client) if not a.startswith("_") and not callable(getattr(client, a, None)))[:40],
            }
        except Exception as exc:  # noqa: BLE001
            out[label] = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:250]}
    return out


def probe_knowledge_base_retrieval() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for label, modname in (("sync", "azure.search.documents.knowledgebases"), ("aio", "azure.search.documents.knowledgebases.aio")):
        try:
            cls = importlib.import_module(modname).KnowledgeBaseRetrievalClient
        except ModuleNotFoundError as exc:
            out[label] = {"status": "not_installed_base", "error": str(exc)[:200]}
            continue
        except Exception as exc:  # noqa: BLE001
            out[label] = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
            continue
        retrieve = getattr(cls, "retrieve", None)
        params = list(inspect.signature(retrieve).parameters) if retrieve else []
        out[label] = {
            "status": "present",
            "init": _sig(cls.__init__),
            "retrieve": _sig(retrieve) if retrieve else "missing",
            "retrieve_has_x_ms_query_source_authorization_param": any("authorization" in p.lower() for p in params),
            "retrieve_params": params,
        }
        try:
            src = inspect.getsource(cls)
            out[label]["source_mentions_x_ms_query_source_authorization"] = "x-ms-query-source-authorization" in src.lower()
        except Exception:  # noqa: BLE001
            pass
    return out


def probe_microsoft_agents() -> dict[str, Any]:
    out: dict[str, Any] = {"distributions": dist_versions([
        "microsoft-agents-hosting-core", "microsoft-agents-hosting-aiohttp", "microsoft-agents-authentication-msal",
        "microsoft-agents-activity"])}
    if all(v == "not_installed" for v in out["distributions"].values()):
        out["status"] = "not_installed_base"
        return out
    out["status"] = "present"
    try:
        core = importlib.import_module("microsoft_agents.hosting.core")
        out["hosting_core_public_names"] = sorted(n for n in dir(core) if not n.startswith("_"))[:300]
    except Exception as exc:  # noqa: BLE001
        out["hosting_core_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def probe_evaluators() -> dict[str, Any]:
    try:
        ev = importlib.import_module("azure.ai.evaluation")
    except ModuleNotFoundError:
        return {"status": "not_installed_base"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
    return {"status": "present", "evaluator_classes": sorted(n for n in dir(ev) if n.endswith("Evaluator")),
            "other_public": sorted(n for n in dir(ev) if not n.startswith("_") and not n.endswith("Evaluator"))[:60]}


def probe_openai_params() -> dict[str, Any]:
    """Feeds P01-T01: does the pinned openai SDK expose the gpt-5.x parameters?"""
    try:
        openai = importlib.import_module("openai")
        chat = importlib.import_module("openai.resources.chat.completions")
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"[:200]}
    out: dict[str, Any] = {"status": "present", "openai_version": getattr(openai, "__version__", None)}
    try:
        params = set(inspect.signature(chat.Completions.create).parameters)
        out["chat_completions_create_params"] = {p: (p in params) for p in (
            "max_tokens", "max_completion_tokens", "reasoning_effort", "verbosity", "temperature",
            "top_p", "tools", "response_format", "prompt_cache_key", "service_tier")}
    except Exception as exc:  # noqa: BLE001
        out["chat_error"] = f"{type(exc).__name__}: {exc}"[:200]
    try:
        resp = importlib.import_module("openai.resources.responses.responses")
        params = set(inspect.signature(resp.Responses.create).parameters)
        out["responses_create_params"] = {p: (p in params) for p in (
            "max_output_tokens", "reasoning", "text", "temperature", "previous_response_id", "conversation", "tools")}
    except Exception as exc:  # noqa: BLE001
        out["responses_error"] = f"{type(exc).__name__}: {exc}"[:200]
    try:
        az = importlib.import_module("openai.lib.azure")
        out["azure_openai_init"] = _sig(az.AsyncAzureOpenAI.__init__)
    except Exception as exc:  # noqa: BLE001
        out["azure_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def probe_mcp() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        af = importlib.import_module("agent_framework")
        out["MCPStreamableHTTPTool.__init__"] = _sig(af.MCPStreamableHTTPTool.__init__)
    except Exception as exc:  # noqa: BLE001
        out["MCPStreamableHTTPTool"] = f"unavailable: {type(exc).__name__}: {exc}"[:200]
    for spec in ("mcp.client.streamable_http:streamable_http_client", "mcp.client.streamable_http:streamablehttp_client"):
        out[spec] = resolve(spec).get("status")
    return out


def probe_agent_session_message() -> dict[str, Any]:
    try:
        af = importlib.import_module("agent_framework")
    except Exception as exc:  # noqa: BLE001
        return {"status": "unavailable", "error": str(exc)[:200]}
    out: dict[str, Any] = {}
    for n in ("AgentSession", "Message", "WorkflowEvent", "WorkflowBuilder"):
        if hasattr(af, n):
            out[n] = {"init": _sig(getattr(af, n).__init__)}
    if hasattr(af, "Agent"):
        out["Agent.run"] = _sig(af.Agent.run)
        out["Agent.create_session"] = _sig(af.Agent.create_session) if hasattr(af.Agent, "create_session") else "missing"
    if hasattr(af, "WorkflowBuilder"):
        out["WorkflowBuilder.members"] = sorted(n for n in dir(af.WorkflowBuilder) if not n.startswith("_"))
    if hasattr(af, "WorkflowContext"):
        out["WorkflowContext.members"] = sorted(n for n in dir(af.WorkflowContext) if not n.startswith("_"))
    return out


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--legacy", action="store_true", help="probe the pre-GA legacy import set (.venv-legacy)")
    ap.add_argument("--out", type=Path, help="write the JSON report here (default: stdout summary only)")
    ap.add_argument("--profile", default=None, help="label recorded in the report (e.g. base, extras)")
    args = ap.parse_args(argv)

    # Some optional packages print non-ASCII status marks at import; keep Windows consoles from raising.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    mode = "legacy" if args.legacy else "maf128"
    required = REQUIRED_LEGACY if args.legacy else REQUIRED_MAF128
    open_specs = OPEN_LEGACY if args.legacy else OPEN_MAF128

    report: dict[str, Any] = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": mode,
        "profile": args.profile or "base",
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "venv": sys.prefix,
        "distributions": dist_versions(PACKAGES_OF_INTEREST),
    }
    if not args.legacy:
        # Plan TARGET set vs what actually resolved on this host (the corporate feed lags public PyPI).
        targets = {"agent-framework-core": "1.28.0", "agent-framework-foundry": "2.1.0",
                   "agent-framework-openai": "1.19.0", "agent-framework-orchestrations": "1.4.2",
                   "azure-ai-projects": "2.12.0", "openai": "3.71.0", "azure-identity": "1.27.1", "mcp": "2.3.0",
                   "azure-monitor-opentelemetry": "1.8.13"}
        installed = report["distributions"]
        report["plan_target_vs_installed"] = {
            k: {"target": v, "installed": installed.get(k), "matches_target": installed.get(k) == v}
            for k, v in targets.items()
        }
    report["required"] = {s: resolve(s) for s in required}
    report["open"] = {s: resolve(s) for s in open_specs}

    if not args.legacy:
        report["probes"] = {
            "agent_session_message_workflow": probe_agent_session_message(),
            "middleware": probe_middleware(),
            "observability": probe_observability(),
            "azure_monitor_configure": probe_azure_monitor(),
            "ai_project_client_telemetry": probe_ai_project_telemetry(),
            "knowledge_base_retrieval_client": probe_knowledge_base_retrieval(),
            "mcp": probe_mcp(),
            "microsoft_agents": probe_microsoft_agents(),
            "azure_ai_evaluation": probe_evaluators(),
            "openai_params": probe_openai_params(),
        }
    else:
        report["probes"] = {
            "openai_params": probe_openai_params(),
            "observability_legacy": _has_text("agent_framework.observability", ["setup_observability", "configure_otel_providers"]),
        }

    failures = [s for s, r in report["required"].items() if r["status"] != "present"]
    report["required_failures"] = failures
    report["summary"] = {
        "required_total": len(required),
        "required_present": len(required) - len(failures),
        "open_total": len(open_specs),
        "open_present": sum(1 for r in report["open"].values() if r["status"] == "present"),
        "open_missing_or_unavailable": sorted(s for s, r in report["open"].items() if r["status"] != "present"),
    }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, sort_keys=False, default=str) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")

    print(f"mode={mode} profile={report['profile']} python={report['python']}")
    for k in ("agent-framework", "agent-framework-core", "agent-framework-foundry", "azure-ai-projects", "openai", "mcp"):
        print(f"  {k}={report['distributions'].get(k)}")
    print(f"required present: {report['summary']['required_present']}/{report['summary']['required_total']}")
    print(f"open present: {report['summary']['open_present']}/{report['summary']['open_total']}")
    if failures:
        print("REQUIRED SYMBOLS MISSING:", ", ".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
