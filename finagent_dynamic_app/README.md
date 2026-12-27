# FinAgent Dynamic App

## Overview

FinAgent Dynamic App is a Microsoft Agent Framework (MAF) reference solution for equity research. The FastAPI backend, React + Vite frontend, and a set of financial specialists cooperate through dynamic planning and human approvals to deliver explainable insights sourced from market data, SEC filings, earnings calls, and technical indicators.

## Key Capabilities

- ReAct-inspired planner assembles tailored research workflows and enforces human approval checkpoints before execution.
- Multi-source data integration across Yahoo Finance (MCP server), Financial Modeling Prep (FMP), SEC EDGAR, and Azure OpenAI reasoning.
- **Azure API Management AI Gateway** integration with authentication, load balancing, rate limiting, monitoring, and security guardrails.
- Cosmos DB-backed persistence for plans, steps, artifacts, and searchable history. Durable MAF workflow checkpoints remain planned work.
- Modern dashboard with plan visualization, dependency graph, live execution monitor, and past session explorer.
- Extensible agent taxonomy based on `finagentsk`, including synthesis agents that leverage dual-context patterns for comprehensive summaries.

## Screenshots

![Homepage](docs/images/homepage_research.png)
![Dynamic Plan](docs/images/researchplan.png)
![Execution Monitor](docs/images/task_inprogress.png)
![History](docs/images/history.png)

## Architecture

```
React UI ─REST/WebSocket──> FastAPI Backend ──> Task Orchestrator (MAF patterns)
                                               │
                                               ├─ Financial Agents (Company, SEC, Earnings, Fundamentals, Technicals, Summarizer)
                                               ├─ Cosmos DB persistence (plans, steps, artifacts)
                                               ├─ Azure APIM AI Gateway (optional) ──> Azure OpenAI / AI Foundry
                                               │   • Authentication (Entra Agent ID)
                                               │   • Load Balancing & Failover
                                               │   • Rate Limiting & Token Tracking
                                               │   • Security Guardrails & Monitoring
                                               └─ Yahoo Finance MCP Server + FMP/EDGAR APIs
```

- **Frontend (`frontend/`)** – React + TypeScript + Tailwind with research form, plan viewer, approval controls, execution timeline, and history.
- **Backend (`backend/app/`)** – FastAPI REST + WebSocket endpoints, task orchestrator, agent registry, Cosmos persistence, telemetry hooks, and helper services.
- **MCP Server (`backend/mcp_servers/`)** – Yahoo Finance Model Context Protocol server packaged for local or Azure Container Apps hosting.
- **Docs (`docs/`)** – Quickstart guide, synthesis agent pattern deep dive, and screenshot library.

## Agent Lineup

| Agent | Focus | Highlights |
| --- | --- | --- |
| Planner | Dynamic planning | ReAct reasoning, dependency mapping, tool selection, approval checkpoints |
| Company | Market intelligence | Yahoo Finance MCP data, real-time quotes, analyst recommendations, market sentiment |
| SEC | Regulatory analysis | Retrieved structured filing sections; unavailable narrative sections are not inferred |
| Earnings | Call insight | Transcript retrieval, outlook extraction, tone analysis |
| Fundamentals | Financial health | Ratio computation, Altman Z-Score, Piotroski F-Score, multi-year trends |
| Technicals | Chart signals | Indicator suite (EMA, RSI, MACD, Bollinger), support/resistance, rating synthesis |
| Summarizer | Synthesis | Investment thesis, risks/opportunities, actionable recommendations |

## Execution Flow

1. User captures the research objective and selects tickers/modules from the dashboard.
2. Planner evaluates the request, available tools, and dependency graph before presenting a plan for approval.
3. User approves, reorders, or removes steps; orchestrator executes agents sequentially while streaming updates.
4. Agents call Yahoo Finance MCP, FMP, and SEC APIs, aggregate insights through Azure OpenAI, and persist artifacts in Cosmos DB.
5. Summarizer produces the final equity brief; history view exposes past sessions for review or rerun.

## Local Setup

### Refactored runtime configuration

The backend uses `accelerator_common` for telemetry, identity validation and Cosmos transport.
`OBS_EXPORT_MODE` selects the shared telemetry exporter. Shared telemetry is initialized
when the app is created, before its ASGI middleware stack is built; process environment
values override `backend/.env` values. The agent factory does not initialize a second
provider or override `OBS_EXPORT_MODE=none`. The module-level app and additional apps
created by `create_app()` share the process providers while each receives request
instrumentation. Local console and configured OTLP span exports pass through the shared
redaction policy. The standalone M365 host installs the same logging redaction policy at
startup; exception logs retain a sanitized traceback and correlation ID. The removed
app-local telemetry initializer and APIM instrumentation-key setting are not used.
`/health` returns 503 until startup
finishes and after shutdown. The lifespan owns one orchestrator for all API routes and
attempts both Cosmos and agent-client cleanup even when either close operation fails.

The `accelerator-common[otlp]` extra supplies the gRPC exporter; HTTP/protobuf needs
the matching OpenTelemetry HTTP exporter. Missing exporters are reported as degraded.
Keep sensitive-data capture off; if explicitly enabled for local synthetic data,
use only a local collector.

For the Caldova development resources, explicitly configure:

```dotenv
COSMOS_DB_DATABASE=accelerator_state
COSMOS_DB_CONTAINER=finagent_sessions
ACCELERATOR_STATE_CONTAINER=finagent_sessions
APIM_AUDIENCE_SCOPE=<environment-id>/.default
```

`COSMOS_ENDPOINT` and `WEBPUBSUB_ENDPOINT` from the infrastructure are accepted alongside
the existing `COSMOSDB_ENDPOINT` and `WEB_PUBSUB_ENDPOINT` aliases. Set the three Cosmos names
above together to avoid unintentionally selecting the read-only legacy fallback.
Deleting a session with any legacy records returns 409 without deleting its active records;
legacy retirement is a separate approved operation.

Requests must carry a valid Entra access token. A cookie-authenticated EasyAuth deployment
must enable its token store and request this API's delegated scope, so that
`X-MS-TOKEN-AAD-ACCESS-TOKEN` contains an API-audience token rather than a Graph token.
The backend validates that token's signature, issuer, audience and expiry just like an
explicit bearer token. A principal-id header alone never authenticates a caller.
These are deployment prerequisites, not evidence that the deployed app is already usable.

For local development, set `AZURE_TENANT_ID` and `AZURE_AUTH_CLIENT_ID` in `backend\.env`
to the tenant and the web API registration exposing `access_as_user`. Sign in with `az login`.
`npm run dev:local` opens a private local browser session and uses that existing delegated
Azure CLI identity through a loopback-only, same-origin development bridge. A per-launch
session capability protects the bridge; the Entra token stays server-side and is validated
by the backend.
This bridge is for a trusted local workstation, not a deployed or shared server. A deployed
EasyAuth app still needs its own approved Entra configuration. No sample user is needed.

After dependencies and `backend\.env` are configured, start the two local servers:

```powershell
cd finagent_dynamic_app
pwsh .\dev.ps1
```

Use the private browser tab opened by the frontend launcher. Backend startup and sign-in do **not** prove Cosmos
data-plane access: the workstation also needs an organization-approved network path and
a scoped Cosmos data role. The existing Yahoo MCP server is a legacy integration and
is not accepted as the planned authenticated MCP replacement. Web PubSub is optional
for chat updates; when unavailable, the UI polls persisted status instead.

See [the quickstart](docs/QUICKSTART.md) for installation and current limitations.

## Environment Variables

Configure `backend/.env` with the following keys:

```
# Models are reached keyless with Microsoft Entra ID: no API key is read by the application.
# Preferred: the APIM AI gateway. APIM_AUDIENCE_SCOPE is "<gateway-app-id>/.default".
APIM_GATEWAY_URL=https://<apim-name>.azure-api.net
APIM_AUDIENCE_SCOPE=<gateway-app-id>/.default
# Alternative without a gateway: a Foundry project endpoint.
# AZURE_AI_PROJECT_ENDPOINT=https://<resource>.services.ai.azure.com/api/projects/<project>
# Logical model roles -> deployment aliases (override per environment).
MODEL_PLANNER=gpt-5.4
MODEL_SPECIALIST=gpt-5.4
MODEL_SYNTHESIZER=gpt-5.6-sol
MODEL_FAST=gpt-5.4-mini
MODEL_ROUTER=model-router

FMP_API_KEY=<fmp-api-key>
YAHOO_FINANCE_ENABLED=true
YAHOO_FINANCE_MCP_URL=http://localhost:8001/sse
MCP_ENABLED=true

SEC_API_KEY=<optional-sec-key>
SEC_USER_AGENT=your-company contact@example.com

# Cosmos DB is accessed keyless (managed identity / developer login): no account key is read.
COSMOSDB_ENDPOINT=https://<account>.documents.azure.com:443/
COSMOS_DB_DATABASE=finagent
# Legacy container: read-only fallback for data written before the shared state store.
COSMOS_DB_CONTAINER=dynamic
# Shared state container: every new write goes here. It must already exist (the app never creates containers).
ACCELERATOR_STATE_CONTAINER=accelerator_state

# Storage is keyless: no storage connection string or account key is read.
AZURE_STORAGE_CONTAINER=financial-reports

APPLICATIONINSIGHTS_CONNECTION_STRING=<optional-app-insights-connection-string>
CORS_ORIGINS=http://localhost:5173,http://localhost:3000
```

## Testing

```powershell
# Backend tests
cd finagent_dynamic_app/backend
pytest

# Frontend tests
cd ../frontend
npm run test
```

## Deployment Notes

- `pwsh .\finagent_dynamic_app\deploy.ps1 -BuildOnly`, run from the repository root with Docker available, builds the primary application image locally without Azure login, push or deployment. Without `-BuildOnly`, the script refuses the retired deployment path.
- Deployment requires the separately approved Caldova Container Apps/private-registry process. The existing `deploy_mcp.ps1` is a legacy script, not a validated or approved cutover path.
- Supply production configuration explicitly through approved infrastructure and Key Vault references, including the exact Cosmos topology and API-audience token settings described above. A local `.env` is not automatically transferred to Azure.

## Documentation

- [Docs Hub](docs/README.md)
- [Quickstart](docs/QUICKSTART.md)
- [Synthesis Agent Pattern](docs/SYNTHESIS_AGENT_PATTERN.md)
- **Azure APIM AI Gateway Integration**:
  - [Quick Start Guide](docs/APIM_QUICKSTART.md) - Get started with APIM in 5 minutes
  - [Integration Overview](docs/APIM_INTEGRATION.md) - Comprehensive capabilities and architecture
  - [Deployment Guide](docs/APIM_DEPLOYMENT_GUIDE.md) - Step-by-step setup instructions
  - [Policy Templates](backend/apim_policies/README.md) - APIM policy documentation

---

FinAgent Dynamic App demonstrates how Microsoft Agent Framework, Azure AI, and Model Context Protocol primitives combine to deliver auditable, human-in-the-loop financial research.
