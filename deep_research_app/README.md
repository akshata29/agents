# Deep Research

Deep Research turns uploaded documents (PDF, DOCX, text) and an optional web fallback into a multi-hop, source-linked research report. It runs on the **GA Microsoft Agent Framework** through the shared `accelerator_common` foundation: Entra-token (keyless) access to the Azure API Management AI gateway for every model call, Cosmos DB for sessions, runs and document metadata, Blob Storage plus Document Intelligence for uploads.

> Status: the backend has been migrated to GA (P02-T03). The checkpoint/human-in-the-loop graph (P03), the IQ knowledge and web adapters (P04), evaluation and the deployed container revision are **not** part of this change and are not claimed. Heuristic confidence/quality scores in the output are not evaluation results.

## What it does

1. **Upload**: `POST /api/files/upload` stores the original in Blob Storage, extracts PDF text with Document Intelligence (`prebuilt-layout`, markdown output) or DOCX/text locally, and records metadata in Cosmos DB.
2. **Research**: pick documents (and optionally the web fallback) and start a run. Planning splits the topic into research areas; each area runs several queries; findings are extracted per source.
3. **Report**: synthesis, review and an executive summary produce a report whose sources are linked (`[n] title` plus URL or document name). A run with no evidence fails with an explicit reason instead of producing an ungrounded report.

Real evidence only: the documents you upload and, when enabled, Tavily web search. There is no canned or replayed content; an unconfigured web fallback reports that it is unavailable.

## Execution modes

| Mode | What runs |
| --- | --- |
| `workflow` (UI default) / `maf-workflow` | The GA workflow graph: planner → three parallel researchers → synthesizer → reviewer → summarizer (`backend/app/maf_workflow.py`). |
| `code` | The programmatic pipeline: sequential planning, concurrent per-area research, sequential writing, validation and summarization (`execute_research_programmatically` in `backend/app/main.py`). |

`workflow` used to select a second, declarative YAML engine. That engine (and `workflows/deep_research.yaml`) was removed: exactly one execution engine runs per mode.

Depth (`quick`, `standard`, `comprehensive`, `exhaustive`) sets the number of research areas (2 to 5), queries and results per query, and the target report length (about 500-1,500 words for `quick` up to 6,000-15,000 for `exhaustive`). In the code pipeline, `comprehensive` and `exhaustive` add a validation pass with refinement; `exhaustive` also adds chain-of-thought synthesis, multi-pass gap-analysis refinement, a multi-perspective analysis and a fact-check *assessment* (a model assessment of the report against the collected sources, not independent verification).

## Run it locally

```powershell
cd deep_research_app/backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c ../../constraints-maf128.txt
copy .env.example .env      # fill in the non-secret settings; see the file for what each one is
az login                    # the developer credential is the only credential
uvicorn app.main:app --reload --port 8000
```

```powershell
cd deep_research_app/frontend
npm install
npm run dev                 # http://localhost:3000
```

The dev server proxies `/api` and `/ws` to `http://localhost:8000`; set `VITE_API_URL` only when the API is elsewhere.

The API validates an Entra bearer token. For local development only, set `ENVIRONMENT=development`, `ALLOW_DEV_SAMPLE_USER=true` and `OBS_ENVIRONMENT=local` to accept token-less requests as a fixed sample user. A deployed browser client needs MSAL or an auth proxy that adds the bearer token (the SPA does not attach one yet).

## Configuration

All settings are environment variables; `backend/.env.example` documents them. No API key, SAS token, connection string or client secret is read.

| Area | Settings |
| --- | --- |
| Model access | `AZURE_AI_PROJECT_ENDPOINT`, `APIM_GATEWAY_URL`, `APIM_AUDIENCE_SCOPE`, `MODEL_PLANNER`/`_SPECIALIST`/`_SYNTHESIZER`/`_FAST`/`_ROUTER` |
| Identity | `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` (managed identity), `AUTH_AUDIENCES` |
| Cosmos DB | `COSMOSDB_ENDPOINT`, `DEEP_RESEARCH_STATE_DATABASE` (default `accelerator_state`), `DEEP_RESEARCH_STATE_CONTAINER` (default `deep_research_sessions`, partition key `/session_id`); optional read-only legacy location `COSMOS_DB_DATABASE` + `COSMOS_DB_CONTAINER` |
| Uploads | `AZURE_BLOB_STORAGE_NAME`, `AZURE_STORAGE_CONTAINER` (default `research-documents`), `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT` (custom-subdomain endpoint) |
| Web fallback | `IQ_WEB_FALLBACK=tavily`, `ALLOW_EXTERNAL_DATA_BOUNDARY=true` and `TAVILY_API_KEY` (a Key Vault reference when deployed) |

The application never creates a Cosmos database or container; the infrastructure provisions them.

## API

| Method and path | Purpose |
| --- | --- |
| `GET /health` | Liveness and content-free component readiness (no auth) |
| `GET /api`, `GET /api/workflow/info` | Service and graph description |
| `POST /api/research/start` | Start a run (`topic`, `depth`, `execution_mode`, `document_ids`, `session_id`, `model_deployment`) |
| `GET /api/research/status/{id}`, `GET /api/research/list` | Status/result and the caller's runs |
| `WS /ws/research/{id}` | Per-execution progress stream (`status`, `task_update`, `progress`, `completed`, `complete`, `error`) |
| `/api/files/*` | `POST /upload`, `GET /documents`, `GET /documents/{id}`, `GET /documents/{id}/content` |
| `/api/sessions/*` | `POST /create`, `GET /`, `GET /user/history`, `GET /topic/{topic}`, `GET /{id}`, `GET /{id}/runs`, `GET /{id}/runs/{run_id}`, `DELETE /{id}` |
| `POST /api/export/{format}` | Export a finished report (`pdf`, `markdown`, `html`) |
| `GET /api/models/*` | Model role/alias catalogue |

Every route except `/health` requires an authenticated caller and is scoped to that caller's data.

## Tests

```powershell
cd deep_research_app/backend
pytest -q
```

The suite uses test doubles for the model, Cosmos DB, Blob Storage, Document Intelligence and Tavily; it proves code paths, not live provider behaviour. Run it from `deep_research_app/backend` (the apps share a top-level `app` package name).

## Deployment

The legacy `deploy.ps1`/`deploy.bat` App Service path (ACR admin credentials, `.env` copied to app settings) predates the keyless design and is superseded by the accelerator infrastructure rollout. Do not use it for the migrated backend. Required deployment wiring (container build context, managed identity and RBAC, Key Vault references, Cosmos settings) is tracked in the migration change record.

## More

- [Documentation index](docs/README.md)
- [Quick start](docs/QUICKSTART.md), [Architecture](docs/ARCHITECTURE.md), [Developer guide](docs/DEVELOPER_GUIDE.md)
- [Backend README](backend/README.md), [Frontend README](frontend/README.md)
