# AI Accelerators Infrastructure-as-Code (`infra/bicep/accelerators/`)

Subscription-scoped Azure Bicep baseline (`P01-T04` / `DL-13`) for the MAF 1.x, Microsoft IQ Layer, and Microsoft Foundry v2 upgrade across `finagent_dynamic_app`, `deep_research_app`, `advisor_productivity_app`, and `patterns/`.

## Governance & Policy Guardrails

- **Allowed Locations (`Deny`):** Regional resources deploy strictly to `eastus2` (primary) and `westcentralus` (secondary failover), plus `global` where required by control-plane schemas.
- **Mandatory Tags (`Deny`):** Every resource group and taggable resource receives `owner` from the deployment environment, `tier: 'dev' | 'stg' | 'prod'`, and `service: 'ai-accelerators'`.
- **Zero Static Secrets:** All Azure data planes disable local/shared-key authentication (`allowSharedKeyAccess: false`, `disableLocalAuth: true`, `enableRbacAuthorization: true`). Third-party fallback keys (`fmp-api-key`, `tavily-api-key`) and `pii-hmac-salt` are child Key Vault secret placeholders with **secret-scoped** `Key Vault Secrets User` RBAC.
- **Dual Cosmos Isolation (`COND-PRIV-03`):** `cosmos-accel-state-*` (`accelerator_state`) is separated at the account boundary from `cosmos-pii-vault-*` (`pii_token_vault`, 24h TTL), whose SQL Data Contributor role is granted **exclusively** to `uami-pii-vault`.

## Module Layout

| Path | Responsibility |
|---|---|
| `main.bicep` | Subscription-scoped entrypoint creating `rg-ai-accel-<env>-eus2` and orchestrating all modules |
| `types.bicep` | Exported `@sealed()` governance, identity, and Foundry model types |
| `main.{dev,stg,prod}.bicepparam` | Environment parameter files (`$1,500` dev, `$2,750` stg, `$5,000` prod budget caps) |
| `modules/identity/` | 8 dedicated UAMIs (`finagent`, `finagent-mcp`, `finagent-m365`, `deepresearch`, `advisor`, `eval`, `apim`, `pii-vault`) via AVM |
| `modules/monitoring/` | Log Analytics (90d cap per `COND-PRIV-08`) + workspace-linked App Insights + Action Group + telemetry ingestion drop `scheduledQueryRules` (`H-11c`) |
| `modules/network/` | Spoke VNet (`10.20.0.0/16`, never `192.168.0.0/24`), 5 NSG-backed subnets, and 11 Private DNS zones (incl. `privatelink.<region>.azurecontainerapps.io`, enabled across `dev`, `stg`, `prod`) |
| `modules/keyvault/` | RBAC-only Key Vault + purge protection + child secret placeholders + per-secret RBAC |
| `modules/cosmos/` | Dual Cosmos accounts (`cosmos-accel-state-*` + isolated private-only `cosmos-pii-vault-*`) and scoped SQL RBAC |
| `modules/search/` | Foundry IQ Azure AI Search (`basic` in `dev`, `standard` S1 2-replica in `stg`/`prod`, RBAC data-plane) via AVM |
| `modules/foundry/` | Primary & optional secondary `AIServices` accounts + Foundry Project v2 + 5 `GlobalStandard` GA deployments + Content Safety, Speech, Language, Doc Intelligence + Private Endpoints (`H-12`) + gated `Microsoft.WebIQ/accounts` (`enableWebIq = false`) |
| `modules/apim/` | VNet-integrated `StandardV2` APIM AI Gateway + Managed Redis (`Balanced_B1` RediSearch + `uami-apim` Data Owner `accessPolicyAssignments`) + Entra UAMI App Insights logger + MI-authenticated Content Safety backend + XML policies (`S-02`, `S-13`, `S-25`, `H-09`, `M-02`, `M-03`) |
| `modules/containerapps/` | Storage (`allowSharedKeyAccess: false`, `allowBlobPublicAccess: false`, 1-day `session-uploads` lifecycle), ACR (with `AcrPull` + `registries` wired on all 5 apps), Web PubSub, internal VNet ACA Environment + dynamic `defaultDomain` Private DNS zone (`H-13`), and 5 Container Apps (`minReplicas: 0` in `dev`, fail-closed `Return401` EasyAuth required before external ingress per `C-01`) |
| `modules/budget/` | `Microsoft.Consumption/budgets` (70/90/100% actual + 100% forecast) + `hitl_approval_audit` Cosmos storage growth & APIM 429/token-limit spike `metricAlerts` (`H-11a`, `H-11b`) |
| `modules/rbac/` | Explicit least-privilege ARM RBAC grants across App Insights, Foundry, Search, Speech/Language (`uami-advisor` only; `uami-pii-vault` excluded per `M-04`), child-container-scoped Storage (`session-uploads`, `research-uploads`, `iq-sec-corpus`, `iq-playbooks` per `M-05`), ACR, Web PubSub, and `hostedAgentPrincipalIds` |

## Environment Configuration

Set `ACCELERATOR_OWNER`, `ACCELERATOR_APIM_PUBLISHER_EMAIL`,
`ACCELERATOR_BUDGET_CONTACT_EMAILS` (comma-separated), `ACCELERATOR_APIM_AUDIENCE`,
and `ACCELERATOR_MCP_AUDIENCE` in the protected GitHub environment for deployment.
Use `ACCELERATOR_ENTRA_AUTH_CLIENT_ID` for EasyAuth (required in staging and
production). Configure `ACCELERATOR_FABRIC_CAPACITY_ID` and
`ACCELERATOR_FABRIC_WORKSPACE_ID` only when binding approved, existing Fabric
resources. The tenant is inherited from the target subscription selected by
Azure sign-in. For local parameter compilation, set the corresponding process
environment variables rather than adding tenant or contact values to source.

## Static Validation Commands

```powershell
$env:ACCELERATOR_OWNER = 'validation'
$env:ACCELERATOR_APIM_PUBLISHER_EMAIL = 'validation@example.com'
$env:ACCELERATOR_BUDGET_CONTACT_EMAILS = 'validation@example.com'
az bicep build --file infra/bicep/accelerators/main.bicep
az bicep build-params --file infra/bicep/accelerators/main.dev.bicepparam --outfile "$env:TEMP/main.dev.parameters.json"
az bicep build-params --file infra/bicep/accelerators/main.stg.bicepparam --outfile "$env:TEMP/main.stg.parameters.json"
az bicep build-params --file infra/bicep/accelerators/main.prod.bicepparam --outfile "$env:TEMP/main.prod.parameters.json"
pwsh -NoProfile -File scripts/test_apim_policy.ps1 -OfflineValidate
pwsh -NoProfile -File scripts/verify_secrets.ps1 -Paths infra,scripts,.github
```

> **Deployment Gate:** `what-if` and live `create` operations are owned strictly by `Squad Deployer` behind the Impactful-Action Gate.
