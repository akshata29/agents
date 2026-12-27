# Architecture

Deep Research is a FastAPI backend plus a React single-page app. The backend runs the research on the **GA Microsoft Agent Framework** and talks to Azure only through keyless (Microsoft Entra) credentials from the shared `accelerator_common` package.

## System overview

```mermaid
flowchart LR
    UI["React SPA (Vite)"] -- "REST, optional WebSocket" --> API["FastAPI backend (app.main)"]
    API --> FILES["/api/files and /api/sessions routers"]
    FILES --> BLOB[("Blob Storage<br/>research-documents")]
    FILES --> DI["Document Intelligence<br/>prebuilt-layout"]
    API --> REPO["ResearchRepository"]
    REPO --> COSMOS[("Cosmos DB<br/>accelerator_state / deep_research_sessions")]
    API --> ENGINE["Execution engines<br/>GA graph | code pipeline"]
    ENGINE --> RUNTIME["ResearchRuntime"]
    RUNTIME --> FACTORY["accelerator_common<br/>FoundryRuntimeFactory"]
    FACTORY -- "Entra token, x-model-role, store=False" --> APIM["APIM AI gateway"]
    APIM --> MODELS["Foundry model deployments"]
    ENGINE -. "optional, real" .-> TAVILY["Tavily web search"]
```

## Components

| Component | Location | Responsibility |
| --- | --- | --- |
| Frontend | `frontend/src` | Research form, document manager, execution monitor (REST polling every 2 s, optional WebSocket), history, export |
| API and pipelines | `backend/app/main.py` | Routes, run bookkeeping (`active_executions`), the code pipeline `execute_research_programmatically`, the graph runner `execute_maf_workflow_research_task`, WebSocket broadcast |
| GA graph | `backend/app/maf_workflow.py` | `WorkflowBuilder(start_executor=...)` graph: planner → researcher_0..2 → synthesizer → reviewer → summarizer |
| Orchestration helpers | `backend/app/maf/orchestrator.py`, `registry.py` | `SequentialBuilder` / `ConcurrentBuilder` from `agent_framework.orchestrations`; the registered planner/writer/reviewer/summarizer agents |
| Model access | `backend/app/services/research_runtime.py` | One seam over `FoundryRuntimeFactory`: role mapping, content-free error type, JSON helpers |
| Advanced passes | `backend/app/advanced_research.py` | Multi-perspective analysis, fact-check *assessment*, gap analysis (model calls through `ResearchRuntime`) |
| Persistence | `backend/app/persistence/research_repository.py` | Sessions, runs and document metadata in Cosmos DB; optional read-only legacy location |
| Identity | `backend/app/auth/principal.py` | Shared bearer-token authentication, ownership checks |
| Uploads | `backend/app/services/{file_handler,document_intelligence_service,document_research_service}.py` | Blob storage, PDF/DOCX/text extraction, the document context given to the models |
| Web fallback | `backend/app/services/tavily_search_service.py` | Real Tavily search when explicitly enabled; explicit unavailability otherwise |
| Export | `backend/app/services/export_service.py` | Markdown, HTML and PDF of a finished report |
| Telemetry | `backend/app/maf/observability.py` | Shared `accelerator_common` initialiser plus a content-free structured-log facade |

When a built frontend exists in `backend/static`, the backend also serves it (SPA fallback for non-API paths).

## Execution flow

1. **Upload**: `POST /api/files/upload` validates the name and size, stores the original in Blob Storage, writes a `document` record to Cosmos DB, then extracts text in the background (Document Intelligence for PDF, `python-docx` for DOCX, UTF-8 for text) and stores the extracted markdown next to the original. Status moves `pending` → `processing` → `completed` or `failed`.
2. **Start**: `POST /api/research/start` authenticates the caller, validates the request (mode, depth, topic, session, model, selected documents), creates the session and run records and schedules the run in the background.
3. **Run** (one engine per mode):
   - `workflow` / `maf-workflow`: the GA graph. The planner returns research areas; three researchers fan out, each running several queries against the optional web fallback and the document context and extracting source-linked findings; the synthesizer fans in and drafts the report; the reviewer edits it; the summarizer writes the executive summary and the final output is assembled with its sources.
   - `code`: sequential planning, concurrent per-area research, sequential synthesis, validation and summarization; deeper depths add refinement, gap analysis, multi-perspective analysis and a fact-check assessment.
   A run with no evidence (no documents and no web fallback) fails immediately with an explicit reason; a run never answers from model memory alone.
4. **Report**: progress is stored in memory for the monitor and broadcast to WebSocket clients of that execution; the final report, summary, sources and metadata are persisted to the run record.
5. **Export**: `POST /api/export/{format}` renders the caller's report; the temporary file is deleted after it is sent.

## Identity and authorization

- Every route except `/health` authenticates a Microsoft Entra bearer token through `accelerator_common.identity` (`AZURE_TENANT_ID`, `AUTH_AUDIENCES`). `x-ms-client-principal` headers are never trusted.
- Sessions, runs, documents, status, stream and export are scoped to the authenticated user; foreign resources answer `404`/`403`.
- Outside local development a missing token is `401`. The fixed sample user exists only when `ENVIRONMENT=development`, `ALLOW_DEV_SAMPLE_USER=true` and `OBS_ENVIRONMENT=local` are all set.
- Browsers cannot add an `Authorization` header to a WebSocket, so the WebSocket is only usable with a non-browser client or local development; the SPA's REST polling covers the monitor. A deployed browser client needs MSAL (or an auth proxy) and a WebSocket ticket scheme; this is outstanding.

## Persistence

| Store | Contents | Notes |
| --- | --- | --- |
| Cosmos DB `accelerator_state` / `deep_research_sessions` (partition key `/session_id`) | `session`, `research_run`, `document` records | Provisioned by infrastructure; the app never creates databases or containers. Defaults can be overridden with `DEEP_RESEARCH_STATE_DATABASE` / `DEEP_RESEARCH_STATE_CONTAINER`. |
| Optional legacy Cosmos location (`COSMOS_DB_DATABASE` + `COSMOS_DB_CONTAINER`) | Earlier sessions and runs | Read-only fallback; never written; legacy checkpoints are never loaded. |
| Blob Storage container `research-documents` | `{session_id}/{file_id}{ext}` and `{session_id}/{file_id}.extracted.md` | Pre-existing container; access by managed identity. |
| Process memory | `active_executions` | Progress of in-flight runs. A restart loses it; runs in flight at that moment stay `pending`/`running` in Cosmos until durable checkpointing (P03) exists. |

## Model access

`ResearchRuntime` builds GA `Agent` instances through `FoundryRuntimeFactory` with `via_apim=True`: the factory authenticates with the Entra credential, routes through the APIM gateway, sets `x-model-role` and defaults to stateless requests (`store=False`). The UI's "model" choice is a deployment alias mapped to a model **role** (planner, specialist, synthesizer, fast, router); `GET /api/models/*` lists the aliases from the accelerator catalogue. Reasoning-class models receive no `temperature`, and token limits are floored by the shared rule.

## Telemetry and privacy

- Telemetry uses the shared initialiser (`accelerator_common.observability`). Content capture is forced off outside `OBS_ENVIRONMENT=local`.
- Logs carry ids, counts, durations and exception **types** only: never the topic, queries, document names or text, URL queries, model output or upstream error bodies.
- The text of uploaded documents and the user's topic **are** sent to the model (that is the product), through the gateway, so selecting a document is consent to that use.
- Known privacy gaps tracked for later gates: Starlette spools multipart uploads and the export service writes a transient file in the OS temp directory (no local-disk guarantee yet); there is no 24-hour purge of uploaded documents; `backend/data/` still contains sample data committed before the migration.

## Out of scope for this migration

The checkpoint/human-in-the-loop graph (P03), IQ knowledge/web adapters replacing the Tavily fallback (P04), shared telemetry cleanup (P02-T05), container build and deployment wiring (P02-T06) and evaluation are not part of this change.
