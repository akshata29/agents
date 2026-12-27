# Getting Started

This guide orients new contributors to the FinAgent Dynamic App codebase and points to the most useful resources for local development.

## What You Are Building

A multi-agent financial research assistant that combines dynamic planning, human approvals, Cosmos DB persistence, and a React dashboard. The solution relies on the Microsoft Agent Framework, Azure OpenAI, Yahoo Finance (via MCP), FMP, and SEC data sources.

## Repository Tour

```
finagent_dynamic_app/
├─ backend/              # FastAPI + MAF orchestrator, agents, persistence
├─ backend/mcp_servers/  # Yahoo Finance MCP server assets
├─ frontend/             # React + Vite dashboard
├─ docs/                 # Quickstart, synthesis pattern, screenshots
├─ scripts/              # PowerShell helpers for setup and dev workflow
├─ deploy.ps1            # Local image build; legacy deployment disabled
├─ deploy_mcp.ps1        # Yahoo Finance MCP deployment
└─ README.md             # Product overview and architecture
```

Key files worth skimming on day one:

- `backend/app/services/task_orchestrator.py` – Plan management and execution logic.
- `backend/app/agents/` – Financial specialist implementations.
- `backend/app/persistence/finagent_state_repository.py` – Cosmos DB state repository (shared `accelerator_common` store, read-only legacy fallback).
- `frontend/src/components/` – Plan view, approval cards, execution monitor, and history browser.

## Local Environment Checklist

1. **Install prerequisites** – Python 3.11+, a supported Node.js LTS release, Azure CLI sign-in, model access, an FMP key, and Cosmos DB. Cosmos requires a reachable endpoint, pre-created database/container and scoped data-plane access. A successful backend startup does not prove that the data plane is reachable.
2. **Copy the backend template** – `copy backend/.env.template backend/.env` and fill in Azure OpenAI, FMP, Cosmos, storage, and telemetry settings.
3. **Install dependencies** – From `backend\`, install `requirements.txt` with `constraints-local-maf128.txt` in a Python environment. Run `npm install` in `frontend\`. The local OpenAI SDK pin remains below the plan target.
4. **Start services** – Run `pwsh .\dev.ps1` from this directory. It starts the backend, verifies its per-launch identity and readiness, then starts authenticated Yahoo MCP and the frontend. The frontend authenticates each backend connection before forwarding a delegated token. The launcher creates ephemeral per-launch secrets; do not copy them into configuration.
5. **Verify** – Use the private browser tab opened by the frontend launcher. A full test requires working Cosmos access, model access, and the data-provider entitlements for the selected steps.

See [`docs/QUICKSTART.md`](docs/QUICKSTART.md) for expanded commands and troubleshooting tips.

## Build the application image

With Docker and its daemon available, run from the repository root:

```powershell
pwsh .\finagent_dynamic_app\deploy.ps1 -BuildOnly
```

This builds `finagent-dynamic-backend:latest` locally using the repository root as the build context. It does not sign in to Azure, push an image, or deploy the application or MCP server. The Linux image uses the frozen root constraints, excluding only the Windows-only `pywin32` pin, and installs `accelerator_common` non-editably.

The Dockerfile-specific `Dockerfile.dockerignore` restricts the root build context to required FinAgent and shared-package inputs, excluding environment files, common private-key filenames/formats, caches, virtual environments, other accelerators, and local history. This does not replace secret scanning or inspection of the actual context on the approved builder. Use a trusted builder. The script's legacy App Service deployment path is disabled; a later deployment must use the approved Caldova Azure Container Apps topology, private networking, and Key Vault references through the deployment approval process.

## Helpful Scripts

- `scripts/setup_backend.ps1` – Creates a virtual environment, installs packages, and prepares `.env` for you.
- `scripts/setup_frontend.ps1` – Installs Node dependencies and seeds `.env`.
- `dev.ps1` – Launches the authenticated Yahoo MCP server, backend, and local-authenticated frontend.

## Documentation Path

1. Start with the main [`README.md`](README.md) for screenshots, architecture, and agent summary.
2. Follow [`docs/QUICKSTART.md`](docs/QUICKSTART.md) to stand up the environment.
3. Review [`docs/SYNTHESIS_AGENT_PATTERN.md`](docs/SYNTHESIS_AGENT_PATTERN.md) to understand the dual-context orchestration model.

## Common Next Steps

- Add new financial data sources by extending `backend/app/agents/` and registering tools with the orchestrator.
- Customize the plan approval flow in `frontend/src/components/PlanView.tsx` and `StepCard.tsx`.
- Enable telemetry by providing an `APPLICATIONINSIGHTS_CONNECTION_STRING` and confirming logs arrive in Azure.
- Prepare for production using the approved Container Apps deployment process; `deploy.ps1` currently supports local image builds only.

## Support

- Backend logging surfaces in the terminal running Uvicorn.
- MCP server output highlights tool availability and rate limit errors.
- Issues and enhancements should be filed through the main repository’s GitHub Issues board.

Welcome aboard—happy shipping!
