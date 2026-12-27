# Developer Guide

How the migrated Deep Research backend is put together and how to change it safely. Read [ARCHITECTURE.md](ARCHITECTURE.md) first for the big picture.

## Layout

```text
deep_research_app/
├── backend/
│   ├── app/
│   │   ├── main.py                  FastAPI app, routes, code pipeline, graph runner, WebSocket
│   │   ├── maf_workflow.py          GA graph (executors, evidence guards, source assembly)
│   │   ├── advanced_research.py     gap analysis, multi-perspective analysis, fact-check assessment
│   │   ├── maf/                     settings, observability, registry, orchestrator, frozen model_params
│   │   ├── services/                research_runtime, tavily_search_service, file/document/export services
│   │   ├── persistence/             research_repository (Cosmos DB)
│   │   ├── auth/principal.py        bearer authentication + ownership checks
│   │   ├── routers/                 /api/files and /api/sessions
│   │   ├── models/                  Pydantic models (runs, sessions, files)
│   │   └── config/research_config.py  per-depth configuration and prompts
│   ├── tests/                       pytest suite (test doubles; see Testing)
│   ├── requirements.txt             runtime dependencies (use with ../../constraints-maf128.txt)
│   └── constraints-legacy.txt       frozen rollback evidence for the retired stack; never install it
├── frontend/                        React + Vite single-page app
├── examples/maf_workflow_example.py HTTP client example
└── docs/
```

## Shared building blocks (do not re-implement)

| Need | Use |
| --- | --- |
| Model calls | `ResearchRuntime.ask(role, name=..., instructions=..., prompt=..., purpose=...)` (wraps `accelerator_common.foundry.FoundryRuntimeFactory`; keyless, APIM, `store=False`) |
| Credentials | `accelerator_common.identity` (`build_credential`, `build_async_credential`); never an API key, SAS or connection string |
| Cosmos DB | `ResearchRepository` (built on `accelerator_common.persistence.CosmosStore`); containers are provisioned by infrastructure |
| Authentication | `app/auth/principal.py` (`authenticate_request_headers`, `assert_owner`) |
| Telemetry | `app/maf/observability.init_observability` (shared initialiser) |
| Feature flags | `accelerator_common.settings.feature_flags` (`IQ_WEB_FALLBACK`, `ALLOW_EXTERNAL_DATA_BOUNDARY`) |

## The GA APIs the code uses

```python
from agent_framework import Agent, Message, Executor, WorkflowBuilder, WorkflowContext, handler
from agent_framework.orchestrations import SequentialBuilder, ConcurrentBuilder

workflow = (
    WorkflowBuilder(start_executor=planner)      # start_executor is required
    .add_fan_out_edges(planner, researchers)
    .add_fan_in_edges(researchers, synthesizer)  # delivers a list once EVERY researcher has sent a message
    .add_edge(synthesizer, reviewer)
    .add_edge(reviewer, summarizer)
    .build()
)

async for event in workflow.run(request, stream=True):
    if event.type == "output":
        ...
    elif event.type == "failed":                 # yielded, not raised; details name the executor and error type
        ...
```

- Event kinds are discriminated with `event.type` (`started`, `status`, `executor_invoked`, `executor_completed`, `executor_failed`, `output`, `failed`, ...), never `isinstance`.
- Fan-in waits for every source, so a researcher that has nothing to report still sends a `skipped` marker instead of staying silent.
- Tools are declared with `@tool(name=..., description=..., approval_mode="never_require")`.
- Agent instructions reach the chat client through `options["instructions"]`; test doubles read them with the `persona_of(messages, options)` helper in `tests/`.

## Execution modes

- **`workflow` / `maf-workflow`**: `maf_workflow.execute_maf_workflow_research(...)`, run by `execute_maf_workflow_research_task` in `main.py`. There is no YAML/declarative engine; the `FEATURE_DECLARATIVE_WORKFLOWS` flag is not consulted.
- **`code`**: `execute_research_programmatically(...)` in `main.py`, using `ResearchOrchestrator` (`app/maf/orchestrator.py`) for the sequential and concurrent phases.

Add a new stage to the graph by writing an `Executor` subclass with an `@handler`, wiring it with an edge, and adding a role to `StageRoles`. Add a new depth setting in `config/research_config.py` (prompts and limits) and in `ModelConfigService`.

## Evidence rules (keep these invariants)

1. Evidence is real: uploaded documents and, only when enabled, Tavily web results. Nothing is replayed or invented; model failures surface as `ResearchModelError` / a failed run, not as substituted text.
2. A run with no evidence fails before any model call (`ResearchEvidenceError`).
3. Every report ends with a source list built from the gathered sources (`ensure_sources_section`).
4. Logs, telemetry and error responses never contain user content (topic, queries, document names or text, URL queries, model output, upstream error bodies). Log ids, counts, lengths and exception types.
5. The web fallback is optional: `TavilySearchService.available` requires the key, `IQ_WEB_FALLBACK=tavily` and `ALLOW_EXTERNAL_DATA_BOUNDARY=true`; otherwise it raises `TavilyUnavailableError` without any network call.

## Configuration

Settings are read by `app/maf/settings.py` (Pydantic settings, keyless; the only secret-bearing alias is `TAVILY_API_KEY`). See `backend/.env.example` and the table in the top-level README. The state location defaults to database `accelerator_state`, container `deep_research_sessions`; set `DEEP_RESEARCH_STATE_DATABASE` / `DEEP_RESEARCH_STATE_CONTAINER` explicitly rather than relying on a guess, and add the optional legacy `COSMOS_DB_DATABASE` + `COSMOS_DB_CONTAINER` pair only when earlier sessions must stay readable.

## Testing

```powershell
cd deep_research_app/backend
pip install -r requirements.txt -c ../../constraints-maf128.txt
pip install "pytest>=8.3,<10" "pytest-asyncio>=0.24"
pytest -q --asyncio-mode=auto
```

- Run from `deep_research_app/backend`: the apps in this repository share a top-level `app` package name, so suites must not be mixed in one process.
- Test doubles stand in for the model, Cosmos DB, Blob Storage, Document Intelligence and Tavily. They prove code paths and contracts, not live provider behaviour.
- `tests/app_harness.py` builds the FastAPI app with those doubles for the route suites; `tests/conftest.py` holds the shared fixtures.
- `tests/test_deep_research_g2_gate.py` is a literal regression guard that fails if retired framework symbols, API-key settings or retired model defaults reappear in active code. It is not evidence that the upgrade gate is met.

## Conventions

- Python 3.11+, type hints, `structlog` with key/value fields (no f-string logging of content).
- New routes authenticate with `Depends(current_principal)` and check ownership.
- Do not create databases or containers at runtime, do not add `.env` credentials, and do not copy a pinned dependency version into `requirements.txt`; versions are pinned centrally in `constraints-maf128.txt`.
