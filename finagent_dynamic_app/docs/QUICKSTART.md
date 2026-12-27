# FinAgent local quickstart

## Prerequisites

- Python 3.11+, Node.js, Azure CLI, and access to the configured model gateway.
- A pre-created Cosmos database and state container, an Entra data-plane role, and
  an organization-approved network path from the workstation to the account.
- An Entra web API registration exposing `access_as_user`, and permission to use
  that delegated scope. A third-party FMP key is needed for FMP-backed research.

The backend's `/health` endpoint reports startup only; it does not test Cosmos.
The existing Yahoo MCP server is a legacy integration, not the planned authenticated
MCP replacement. Some FMP features, such as transcripts, require a provider entitlement.

## Configure and install

From the repository root, create a Python environment if you do not already have one:

```powershell
cd .\finagent_dynamic_app\backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints-local-maf128.txt
if (-not (Test-Path .env)) { Copy-Item .env.template .env }
```

Set these values in `backend\.env` without copying secrets into source control:

- `AZURE_TENANT_ID` and `AZURE_AUTH_CLIENT_ID`: the tenant and web API registration.
- `APIM_GATEWAY_URL` and `APIM_AUDIENCE_SCOPE`, or `AZURE_AI_PROJECT_ENDPOINT`;
  configure the `MODEL_*` aliases for the available deployments.
- `COSMOSDB_ENDPOINT`, `COSMOS_DB_DATABASE`, `COSMOS_DB_CONTAINER`, and
  `ACCELERATOR_STATE_CONTAINER`. The last is the write container; a different
  `COSMOS_DB_CONTAINER` is treated as a read-only legacy fallback.
- `FMP_API_KEY` for the third-party financial provider. In Azure, use an approved
  Key Vault reference rather than a plaintext application setting.
- Optionally `WEB_PUBSUB_ENDPOINT`; chat falls back to persisted-status polling
  if realtime access is unavailable.

The local constraints use MAF core 1.28 but retain OpenAI SDK 3.66 because the
planned 3.71 target was unavailable from the configured feed. They are a local
verification baseline, not a production dependency-gate pass.

```powershell
cd ..\frontend
npm install
az login
```

## Start

From `finagent_dynamic_app`:

```powershell
pwsh .\dev.ps1
```

The frontend launcher opens a private local session in your browser. The local
frontend uses the signed-in Azure CLI identity to obtain a delegated token
server-side and forwards it only to the loopback backend. A per-launch session
capability and same-origin checks protect the bridge; the backend verifies the
Entra token, which is not sent to browser JavaScript. Each backend connection is
authenticated with a per-launch challenge before the bridge forwards a token.
Use this mode only on a trusted workstation. Start the stack with `dev.ps1`;
independently started local-cli frontend and backend processes do not share the
required launch identity and fail closed.

The UI reports backend startup and Entra sign-in separately. Submit a research
objective and approve its steps only after required services are reachable.

## Troubleshooting

- **Sign-in unavailable:** run `az login`, verify `AZURE_TENANT_ID` and
  `AZURE_AUTH_CLIENT_ID`, and confirm delegated scope consent. The local scope
  defaults to `api://<client-id>/access_as_user`; an explicitly configured
  `FINAGENT_LOCAL_AUTH_SCOPE` can select another delegated scope.
- **Tasks unavailable or plan creation fails:** verify the Cosmos data-plane
  role and the organization-approved network route. If policy disables public
  access, the policy/network owner must authorize a compliant path or exception.
- **FMP HTTP 402/403:** check provider subscription and endpoint entitlement;
  missing transcripts or data are reported as unavailable, not invented.
- **Realtime unavailable:** chat can poll actual persisted state, but Web PubSub
  itself remains unavailable until its network and identity access are fixed.
- **Model calls fail:** check the gateway scope, model aliases, identity roles,
  and deployment quota.

No local mock, startup check, or individual provider call is an end-to-end pass.
