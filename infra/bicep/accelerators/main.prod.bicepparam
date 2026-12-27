using './main.bicep'

/* Environment-specific values are provided by the deployment environment. */

param environmentName = 'prod'
param workloadName = 'accel'
param primaryLocation = 'eastus2'
param secondaryLocation = 'westcentralus'
param searchLocation = 'westcentralus'

// Mandatory Caldova sredemo-foundation Deny-policy tags
param tags = {
  owner: readEnvironmentVariable('ACCELERATOR_OWNER')
  tier: 'prod'
  service: 'ai-accelerators'
}

// Networking & Gateway (D15: StandardV2 default; switch to PremiumV2 if private inbound required)
param apimSkuName = 'StandardV2'
param apimGatewayAudience = readEnvironmentVariable('ACCELERATOR_APIM_AUDIENCE', 'api://apim-ai-accelerators')
param mcpYahooAudience = readEnvironmentVariable('ACCELERATOR_MCP_AUDIENCE', 'api://mcp-yahoo-finance')
param apimPublisherEmail = readEnvironmentVariable('ACCELERATOR_APIM_PUBLISHER_EMAIL')
param deployManagedRedis = true
param deployPrivateNetworking = true
param shouldDeploySecondaryFoundry = true

// Gated Preview / External Capabilities & C-01 Fail-Closed EasyAuth Guardrails
// REQUIRED before prod deploy: provide ACCELERATOR_ENTRA_AUTH_CLIENT_ID from the protected environment.
// main.bicep enforces fail('entraAuthClientId is required in stg and prod to enforce Return401 EasyAuth.') if left null or 00000000-0000-0000-0000-000000000000 at deploy/what-if time, while compiling cleanly in az bicep build-params.
param enableWebIq = false
param enableKeyVaultSecretRefs = false
param allowUnauthenticatedDevIngress = false
var authClientId = readEnvironmentVariable('ACCELERATOR_ENTRA_AUTH_CLIENT_ID', '')
param entraAuthClientId = empty(authClientId) ? null : authClientId
param hostedAgentPrincipalIds = []

// Optional FabricIQ Capacity & Workspace Wiring (set deployFabricCapacity = true for PAYG CU or populate existing SaaS IDs)
param deployFabricCapacity = false
param fabricExistingCapacityId = readEnvironmentVariable('ACCELERATOR_FABRIC_CAPACITY_ID', '')
param fabricWorkspaceId = readEnvironmentVariable('ACCELERATOR_FABRIC_WORKSPACE_ID', '')

// Observability & FinOps Guardrails (DL-09: $5,000/mo cap)
param dailyLogQuotaGb = 10
param budgetMonthlyAmountUsd = 5000
param budgetStartDate = '2026-12-01T00:00:00Z'
param budgetContactEmails = split(readEnvironmentVariable('ACCELERATOR_BUDGET_CONTACT_EMAILS'), ',')
param budgetActionGroupId = null
