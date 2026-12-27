# Microsoft Agent Framework Patterns (GA)

## Overview

The Patterns sandbox is the **proving ground** for the accelerator's GA Microsoft Agent Framework (MAF) recipe: six
orchestration patterns, a FastAPI backend and a React + Vite frontend. It is built on the shared
`accelerator_common` package (settings, keyless identity, Foundry/APIM client factory, observability, Cosmos), so the
three apps (`finagent_dynamic_app`, `deep_research_app`, `advisor_productivity_app`) can copy the same recipe.

- Orchestrations come from `agent_framework.orchestrations` (`agent-framework-orchestrations`), agents are GA
  `agent_framework.Agent` objects, events are `WorkflowEvent` discriminated by `event.type`.
- Model access is **keyless** and goes through the **APIM AI gateway** (`/foundry/openai/v1`, Entra bearer for the
  gateway app, `x-model-role` header) or directly to the Foundry project. No API keys, no client secrets.
- No simulated or canned fallbacks: a failing run is reported as `failed` with its real error.

## Patterns

| Pattern | Agents | GA building block |
| --- | --- | --- |
| Sequential | Planner → Researcher → Writer → Reviewer | `SequentialBuilder(participants=[...], output_from="all")` |
| Concurrent | Summarizer, ProsCons, RiskAssessor | `ConcurrentBuilder(participants=[...], intermediate_output_from="all")` |
| Group Chat | Writer, Reviewer, Moderator | `GroupChatBuilder(participants, selection_func, termination_condition, max_rounds)` |
| Handoff | Router → Status / Returns / Support | `HandoffBuilder(participants, termination_condition).with_start_agent().add_handoff()` |
| Magentic | Planner, Researcher, Writer, Validator + manager | `MagenticBuilder(participants, manager_agent, max_round_count, ...)` |
| Deep Research (ReAct) | Planner (probe tool), Researcher, concurrent searchers, Writer, Analyst, Reviewer | `@tool`, `client.get_web_search_tool()`, `ConcurrentBuilder`, `agent.run(..., stream=True)` |

## The GA recipe in 30 lines

```python
from agent_framework.orchestrations import SequentialBuilder
from common.agents import AgentFactory                      # wraps accelerator_common.foundry.FoundryRuntimeFactory
from common.workflow_utils import collect_contributions     # folds WorkflowEvent streams

factory = AgentFactory()                                     # APIM gateway (APIM_GATEWAY_URL) or Foundry project
planner, writer = factory.create_planner_agent(), factory.create_writer_agent()   # GA Agent(client, instructions, name=...)

workflow = SequentialBuilder(participants=[planner, writer], output_from="all").build()   # constructor args, not .participants()
contributions = await collect_contributions(workflow, "Plan a tea shop", event_types=("output",))
# workflow.run(task, stream=True) -> async stream of WorkflowEvent; event.type in
# {"output", "intermediate", "failed", "request_info", "executor_completed", ...}
```

Things that differ from the pre-GA preview API (all verified live against the APIM gateway):

- The default workflow output is only the **last** participant's response. Choose what surfaces with
  `output_from=` / `intermediate_output_from=` (`"all"`, `"all_other"` or participant names).
- Through the stateless APIM pool agents are built with `store=False` (otherwise a re-invoked agent chains a
  `previous_response_id` the pool cannot resolve: HTTP 400 "Previous response ... not found").
- `HandoffBuilder` requires every participant to be created with `require_per_service_call_history_persistence=True`
  (`AgentFactory.derive(...)` does this) and ends only via `termination_condition` (otherwise it waits for the next
  user turn with `event.type == "request_info"`).
- Middleware is `process(context, call_next)` with a **no-argument** `call_next()`; block a request by setting
  `context.result` and raising `MiddlewareTermination`.

## Backend setup

```powershell
cd patterns/backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt            # installs ../../accelerator_common (pins MAF, Azure SDKs centrally)
copy .env.example .env                     # APIM gateway or Foundry project endpoint; keyless
az login                                   # local developer credential (managed identity in Azure)
python validate.py                         # live check: GA surface, config, an Agent call, Sequential + Concurrent
uvicorn api:app --reload --port 8001
```

Key environment variables (see `.env.example`):

- `APIM_GATEWAY_URL`, `APIM_AUDIENCE_SCOPE` (or `APIM_GATEWAY_AUDIENCE`), `AZURE_TENANT_ID` – model access through the
  APIM AI gateway (`Gateway.Invoke` bearer).
- `AZURE_AI_PROJECT_ENDPOINT` – direct Foundry project access when no gateway is configured.
- `PATTERNS_MODEL_ROLE` (default `fast`) and `MODEL_<ROLE>` overrides – role → deployment via `ModelAliasResolver`.
- `AUTH_AUDIENCES` + `AZURE_TENANT_ID` – Entra JWT validation for the API. Local development only:
  `ENVIRONMENT=development` + `ALLOW_DEV_SAMPLE_USER=true` enables an unverified sample user.
- `COSMOSDB_ENDPOINT`, `COSMOS_DB_DATABASE`, `COSMOS_DB_CONTAINER` – optional keyless persistence.
- `APPLICATIONINSIGHTS_CONNECTION_STRING`, `OBS_ENVIRONMENT` – telemetry (`accelerator_common.observability`).

### Tests

```powershell
.\.venv-maf128\Scripts\python -m pytest accelerator_common\tests patterns\backend -q
```

The unit tests use a local chat-client double for the model only; `validate.py` is the live proof.

### Docker

The image installs `accelerator_common`, so build from the **repository root**:

```powershell
docker build -f patterns/Dockerfile -t patterns .
```

## Key endpoints

- `GET /patterns` – pattern catalog; `GET /patterns/{name}` – one pattern.
- `POST /patterns/execute` – start a run `{ "pattern": "sequential", "task": "...", "mode": "..." }` (authenticated).
- `GET /patterns/status/{execution_id}` – status, progress and agent outputs (owner only).
- `GET /patterns/history` / `GET /patterns/history/cosmos` – the caller's history (never another user's).
- `GET /system/status`, `GET /health` – configuration and liveness.

Identity is an Entra bearer JWT validated against the tenant JWKS; the `x-ms-client-principal*` headers are never trusted.

## Project layout

```
patterns/
├── backend/
│   ├── api.py                 # FastAPI app (Entra JWT, per-user isolation, accelerator_common telemetry)
│   ├── common/                # AgentFactory (GA Agent), workflow_utils (WorkflowEvent folding), runtime
│   ├── sequential/ concurrent_pattern/ group_chat/ handoff/ magentic/ react/
│   ├── middleware/            # GA agent + function middleware
│   ├── persistence/           # PatternRepository over accelerator_common.CosmosStore
│   ├── tests/                 # unit tests + Gate G2 scan
│   └── validate.py            # live validation against the configured endpoint
├── frontend/                  # React UI
└── Dockerfile                 # repo-root build context
```

## Extending the sandbox

- Add a pattern: implement a module that returns `[{agent, input, output, timestamp}]` and register it in
  `PATTERN_FUNCTIONS` in `backend/api.py`.
- Use `AgentFactory.create_agent(name, instructions, tools)` for every agent so role/model/APIM handling stays shared.
- Prefer `@tool(approval_mode="never_require" | "always_require")` for function tools.
