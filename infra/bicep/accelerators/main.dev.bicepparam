using './main.bicep'

/* Environment-specific values are provided by the deployment environment. */

param environmentName = 'dev'
param workloadName = 'accel'
param primaryLocation = 'eastus2'
param secondaryLocation = 'westcentralus'
param searchLocation = 'westcentralus'

// Mandatory Caldova sredemo-foundation Deny-policy tags
param tags = {
  owner: readEnvironmentVariable('ACCELERATOR_OWNER')
  tier: 'dev'
  service: 'ai-accelerators'
}

// Networking & Gateway (D15 confirmed: StandardV2 in dev; H-12/M-04: Private Spoke 10.20.0.0/16 enabled so Caldova MCAPSGovDeployPolicies Modify rules never break dev reachability)
param apimGatewayAudience = readEnvironmentVariable('ACCELERATOR_APIM_AUDIENCE', 'api://apim-ai-accelerators')
param mcpYahooAudience = readEnvironmentVariable('ACCELERATOR_MCP_AUDIENCE', 'api://mcp-yahoo-finance')
param apimSkuName = 'StandardV2'
param apimPublisherEmail = readEnvironmentVariable('ACCELERATOR_APIM_PUBLISHER_EMAIL')
param deployManagedRedis = true
param deployPrivateNetworking = true
param shouldDeploySecondaryFoundry = false

// Gated Preview / External Capabilities & C-01 EasyAuth Guardrails
param enableWebIq = false
param enableKeyVaultSecretRefs = false
param allowUnauthenticatedDevIngress = false
var authClientId = readEnvironmentVariable('ACCELERATOR_ENTRA_AUTH_CLIENT_ID', '')
param entraAuthClientId = empty(authClientId) ? null : authClientId
param hostedAgentPrincipalIds = []

param deployFabricCapacity = false
param fabricExistingCapacityId = readEnvironmentVariable('ACCELERATOR_FABRIC_CAPACITY_ID', '')
param fabricWorkspaceId = readEnvironmentVariable('ACCELERATOR_FABRIC_WORKSPACE_ID', '')
param fabricSkuName = 'F2'

// Observability & FinOps Guardrails (DL-09: $1,500 base + $50 Standard_S1 Web PubSub private-link SKU = $1,550/mo cap)
param dailyLogQuotaGb = 1
param budgetMonthlyAmountUsd = 1550
param budgetStartDate = '2026-12-01T00:00:00Z'
param budgetContactEmails = split(readEnvironmentVariable('ACCELERATOR_BUDGET_CONTACT_EMAILS'), ',')
param budgetActionGroupId = null
