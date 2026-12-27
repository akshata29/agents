targetScope = 'subscription'

metadata name = 'AI Accelerators Subscription Orchestrator'
metadata description = 'Deploys modular Foundry v2, IQ, Cosmos, APIM, ACA, Budget, and RBAC resources in the target subscription.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from './types.bicep'

/* ============================================================================
   Core Governance & Regional Parameters
   ============================================================================ */

@description('Target environment tier (dev, stg, or prod).')
param environmentName EnvironmentTier

@description('Primary policy-allowed Azure region (eastus2).')
param primaryLocation AllowedAzureLocation = 'eastus2'

@description('Secondary policy-allowed failover Azure region (westcentralus).')
param secondaryLocation AllowedAzureLocation = 'westcentralus'

@description('Policy-allowed Azure region for Azure AI Search (defaults to secondaryLocation westcentralus to bypass eastus2 capacity exhaustion while keeping peSearch in primaryLocation).')
param searchLocation AllowedAzureLocation = secondaryLocation

@description('Mandatory resource tags enforced by Caldova sredemo-foundation Deny policies.')
param tags MandatoryResourceTags

@description('Microsoft Entra tenant ID of the target subscription.')
param tenantId string = subscription().tenantId

@description('Short workload slug used in resource naming.')
param workloadName string = 'accel'

/* ============================================================================
   Identity & Security Parameters
   ============================================================================ */

@description('Whether to attach Key Vault secretRef bindings on Container Apps (set true after out-of-band secrets are enabled).')
param enableKeyVaultSecretRefs bool = false

@description('Dev-only emergency override allowing external Container Apps ingress without Return401 EasyAuth. Must remain false in committed .bicepparam files and fails closed outside dev.')
param allowUnauthenticatedDevIngress bool = false

@description('Entra application client ID enabling Container Apps Return401 EasyAuth (required in stg and prod; when absent in dev, external ingress is disabled).')
param entraAuthClientId string?

@description('Optional Entra Agent ID service principal object IDs for opt-in Foundry Hosted Agents (EC-35).')
param hostedAgentPrincipalIds string[] = []

@description('Optional Entra client ID mapped to accelApp=hosted in APIM S-02 allowlist.')
param hostedAgentsClientId string?

/* ============================================================================
   Networking & Gateway Parameters
   ============================================================================ */

@description('Entra audience URI validated by APIM on /foundry/* and /mcp/* inbound requests.')
param apimGatewayAudience string = 'api://apim-ai-accelerators'

@description('Administrator email address required by Azure API Management.')
param apimPublisherEmail string

@description('Publisher display name for Azure API Management.')
param apimPublisherName string = 'AI Accelerators FinServ Platform'

@description('APIM SKU tier (StandardV2 confirmed for dev and prod default per D15).')
param apimSkuName 'StandardV2' | 'PremiumV2' = 'StandardV2'

@description('Whether to deploy Azure Managed Redis (Balanced_B1 RediSearch) for opt-in APIM semantic caching.')
param deployManagedRedis bool = true

@description('Whether to deploy the 10.20.0.0/16 private spoke VNet, Private DNS zones, and Private Endpoints.')
param deployPrivateNetworking bool = false

@description('Entra audience URI for the internal Yahoo Finance MCP 2.x server.')
param mcpYahooAudience string = 'api://mcp-yahoo-finance'

@description('Spoke VNet CIDR (strictly 10.20.0.0/16; never 192.168.0.0/24 per L3-W49).')
@allowed([
  '10.20.0.0/16'
])
param vnetAddressPrefix string = '10.20.0.0/16'

/* ============================================================================
   Foundry, Compute, Monitoring & Budget Parameters
   ============================================================================ */

@description('Bootstrap container image used prior to CI/CD image push.')
param bootstrapContainerImage string = 'mcr.microsoft.com/k8se/quickstart:latest'

@description('Optional Azure Monitor Action Group resource ID for budget alerts.')
param budgetActionGroupId string?

@description('Notification email list for monthly RG consumption budget alerts.')
@minLength(1)
param budgetContactEmails string[]

@description('Monthly USD spending cap ($1,550 dev incl. Standard_S1 Web PubSub + SaaS FabricIQ, $2,750 stg, $5,000 prod per DL-09 + Council Cost #11).')
param budgetMonthlyAmountUsd int

@description('ISO-8601 first-of-month UTC start date for the monthly consumption budget.')
param budgetStartDate string = '2026-12-01T00:00:00Z'

@description('Daily Log Analytics ingestion cap in GiB (1 dev, 3 stg, 10 prod per DL-09).')
param dailyLogQuotaGb int = 1

@description('Whether to deploy a live Microsoft.Fabric/capacities@2023-11-01 capacity for FabricIQ integration.')
param deployFabricCapacity bool = false

@description('Opt-in flag for preview Microsoft.WebIQ/accounts@2026-06-01-preview (must remain false until D2 + H-6).')
param enableWebIq bool = false

@description('Entra user UPNs or service principal object IDs granted Fabric Capacity Administrator permissions (required when deployFabricCapacity is true).')
param fabricAdminMembers string[] = []

@description('Optional pre-existing Microsoft Fabric SaaS/Trial/PP capacity ID or ARM resource ID when deployFabricCapacity is false.')
param fabricExistingCapacityId string = ''

@description('Microsoft Fabric capacity SKU name (default F2; pauseable via az resource invoke-action --action suspend).')
@allowed([
  'F2'
  'F4'
  'F8'
  'F16'
  'F32'
  'F64'
  'F128'
  'F256'
  'F512'
  'F1024'
  'F2048'
])
param fabricSkuName string = 'F2'

@description('Optional pre-existing Microsoft FabricIQ workspace GUID wired to finagent and advisor workloads.')
param fabricWorkspaceId string = ''

@description('Whether to deploy the secondary Foundry failover account in westcentralus.')
param shouldDeploySecondaryFoundry bool = false

/* ============================================================================
   Variables
   ============================================================================ */

var regionShortMap = {
  eastus2: 'eus2'
  westcentralus: 'wcus'
}
var primaryRegionShort string = regionShortMap[primaryLocation]
var secondaryRegionShort string = regionShortMap[secondaryLocation]
var searchRegionShort string = regionShortMap[searchLocation]
var resourceGroupName string = 'rg-ai-${workloadName}-${environmentName}-${primaryRegionShort}'

var deterministicSuffix string = take(
  uniqueString(subscription().id, resourceGroupName, workloadName, environmentName),
  5
)
var apimServiceName string = 'apim-${workloadName}-${environmentName}-${primaryRegionShort}-${deterministicSuffix}'
var apimDeterministicGatewayUrl string = 'https://${apimServiceName}.azure-api.net'

// C-01 fail-closed EasyAuth & external ingress guards
var validatedAllowUnauthDevIngress bool = allowUnauthenticatedDevIngress && environmentName != 'dev'
  ? fail('allowUnauthenticatedDevIngress cannot be true outside dev.')
  : allowUnauthenticatedDevIngress

var validatedEntraAuthClientId string? = environmentName != 'dev' && (empty(entraAuthClientId) || entraAuthClientId == '00000000-0000-0000-0000-000000000000')
  ? fail('entraAuthClientId is required in stg and prod to enforce Return401 EasyAuth.')
  : entraAuthClientId

// Fail-closed Fabric capacity administrator guard
var validatedFabricAdminMembers string[] = deployFabricCapacity && empty(fabricAdminMembers)
  ? fail('fabricAdminMembers must contain at least one Entra administrator UPN or object ID when deployFabricCapacity is true.')
  : fabricAdminMembers

var effectiveFabricCapacityId string = deployFabricCapacity
  ? fabric!.outputs.capacityResourceId
  : fabricExistingCapacityId

/* ============================================================================
   Primary Resource Group (Enforces Mandatory Caldova Tags)
   ============================================================================ */

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: primaryLocation
  tags: tags
}

/* ============================================================================
   Modular Resource-Group Deployments
   ============================================================================ */

module identity './modules/identity/main.bicep' = {
  scope: rg
  params: {
    environmentName: environmentName
    location: primaryLocation
    regionShort: primaryRegionShort
    tags: tags
  }
}

module monitoring './modules/monitoring/main.bicep' = {
  scope: rg
  params: {
    alertContactEmails: budgetContactEmails
    dailyQuotaGb: dailyLogQuotaGb
    environmentName: environmentName
    existingActionGroupId: budgetActionGroupId
    location: primaryLocation
    regionShort: primaryRegionShort
    tags: tags
    workloadName: workloadName
  }
}

module network './modules/network/main.bicep' = {
  scope: rg
  params: {
    apimSkuName: apimSkuName
    deployPrivateNetworking: deployPrivateNetworking
    environmentName: environmentName
    location: primaryLocation
    regionShort: primaryRegionShort
    tags: tags
    vnetAddressPrefix: vnetAddressPrefix
    workloadName: workloadName
  }
}

module keyvault './modules/keyvault/main.bicep' = {
  scope: rg
  params: {
    deepresearchPrincipalId: identity.outputs.identities.deepresearch.principalId
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneKeyVaultId: network.outputs.?dnsZoneKeyVaultId
    environmentName: environmentName
    finagentPrincipalId: identity.outputs.identities.finagent.principalId
    location: primaryLocation
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    piiVaultPrincipalId: identity.outputs.identities.piiVault.principalId
    regionShort: primaryRegionShort
    tags: tags
    tenantId: tenantId
    workloadName: workloadName
  }
}

module cosmos './modules/cosmos/main.bicep' = {
  scope: rg
  params: {
    appStatePrincipalIds: [
      identity.outputs.identities.finagent.principalId
      identity.outputs.identities.finagentM365.principalId
      identity.outputs.identities.deepresearch.principalId
      identity.outputs.identities.advisor.principalId
      identity.outputs.identities.eval.principalId
    ]
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneCosmosId: network.outputs.?dnsZoneCosmosId
    environmentName: environmentName
    hostedAgentPrincipalIds: hostedAgentPrincipalIds
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    piiVaultPrincipalId: identity.outputs.identities.piiVault.principalId
    primaryLocation: primaryLocation
    primaryRegionShort: primaryRegionShort
    secondaryLocation: secondaryLocation
    tags: tags
    workloadName: workloadName
  }
}

module search './modules/search/main.bicep' = {
  scope: rg
  params: {
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneSearchId: network.outputs.?dnsZoneSearchId
    environmentName: environmentName
    location: searchLocation
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    privateEndpointLocation: primaryLocation
    regionShort: searchRegionShort
    tags: tags
    workloadName: workloadName
  }
}

module foundry './modules/foundry/main.bicep' = {
  scope: rg
  params: {
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneCognitiveServicesId: network.outputs.?dnsZoneCognitiveServicesId
    dnsZoneFoundryOpenAiId: network.outputs.?dnsZoneFoundryOpenAiId
    dnsZoneFoundryServicesId: network.outputs.?dnsZoneFoundryServicesId
    enableWebIq: enableWebIq
    environmentName: environmentName
    foundryAgentsSubnetResourceId: network.outputs.?foundryAgentsSubnetResourceId
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    primaryLocation: primaryLocation
    primaryRegionShort: primaryRegionShort
    secondaryLocation: secondaryLocation
    secondaryRegionShort: secondaryRegionShort
    shouldDeploySecondaryFoundry: shouldDeploySecondaryFoundry
    tags: tags
    workloadName: workloadName
  }
}

module fabric './modules/fabric/main.bicep' = if (deployFabricCapacity) {
  scope: rg
  params: {
    environmentName: environmentName
    fabricAdminMembers: validatedFabricAdminMembers
    fabricSkuName: fabricSkuName
    location: primaryLocation
    regionShort: primaryRegionShort
    tags: tags
    workloadName: workloadName
  }
}

module containerapps './modules/containerapps/main.bicep' = {
  scope: rg
  params: {
    acaSubnetResourceId: network.outputs.?acaSubnetResourceId
    allowUnauthenticatedDevIngress: validatedAllowUnauthDevIngress
    apimGatewayAudience: apimGatewayAudience
    apimGatewayUrl: apimDeterministicGatewayUrl
    appInsightsConnectionString: monitoring.outputs.appInsightsConnectionString
    bootstrapContainerImage: bootstrapContainerImage
    cosmosStateEndpoint: cosmos.outputs.stateAccountEndpoint
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneAcrId: network.outputs.?dnsZoneAcrId
    dnsZoneBlobId: network.outputs.?dnsZoneBlobId
    dnsZoneWebPubSubId: network.outputs.?dnsZoneWebPubSubId
    docIntelligenceEndpoint: foundry.outputs.docIntelligenceEndpoint
    enableKeyVaultSecretRefs: enableKeyVaultSecretRefs
    entraAuthClientId: validatedEntraAuthClientId
    environmentName: environmentName
    fabricExistingCapacityId: effectiveFabricCapacityId
    fabricWorkspaceId: fabricWorkspaceId
    fmpSecretUri: keyvault.outputs.fmpSecretUri
    identities: identity.outputs.identities
    languageEndpoint: foundry.outputs.languageEndpoint
    location: primaryLocation
    logAnalyticsResourceId: monitoring.outputs.logAnalyticsResourceId
    mcpYahooAudience: mcpYahooAudience
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    regionShort: primaryRegionShort
    searchEndpoint: search.outputs.searchEndpoint
    speechEndpoint: foundry.outputs.speechEndpoint
    tags: tags
    tavilySecretUri: keyvault.outputs.tavilySecretUri
    tenantId: tenantId
    vnetResourceId: network.outputs.?vnetResourceId
    workloadName: workloadName
  }
}

@description('Policy-allowed Azure region for Azure Managed Redis (defaults to secondaryLocation westcentralus to bypass eastus2 capacity exhaustion while keeping peRedis in primaryLocation).')
param redisLocation AllowedAzureLocation = secondaryLocation

var redisRegionShort string = regionShortMap[redisLocation]

module apim './modules/apim/main.bicep' = {
  scope: rg
  params: {
    apimGatewayAudience: apimGatewayAudience
    apimPublisherEmail: apimPublisherEmail
    apimPublisherName: apimPublisherName
    apimServiceName: apimServiceName
    apimSkuName: apimSkuName
    apimSubnetResourceId: network.outputs.?apimSubnetResourceId
    appInsightsConnectionString: monitoring.outputs.appInsightsConnectionString
    appInsightsResourceId: monitoring.outputs.appInsightsResourceId
    contentSafetyEndpoint: foundry.outputs.contentSafetyEndpoint
    deployManagedRedis: deployManagedRedis
    deployPrivateNetworking: deployPrivateNetworking
    dnsZoneRedisId: network.outputs.?dnsZoneRedisId
    environmentName: environmentName
    foundryPrimaryOpenAiEndpoint: foundry.outputs.foundryPrimaryOpenAiEndpoint
    foundryPrimaryServicesEndpoint: foundry.outputs.foundryPrimaryServicesEndpoint
    foundryProjectEndpoint: foundry.outputs.foundryProjectEndpoint
    foundrySecondaryServicesEndpoint: foundry.outputs.?foundrySecondaryServicesEndpoint
    hostedAgentsClientId: hostedAgentsClientId
    identities: identity.outputs.identities
    location: primaryLocation
    mcpYahooAudience: mcpYahooAudience
    mcpYahooBackendUrl: containerapps.outputs.mcpYahooInternalUrl
    peSubnetResourceId: network.outputs.?peSubnetResourceId
    redisLocation: redisLocation
    redisRegionShort: redisRegionShort
    regionShort: primaryRegionShort
    tags: tags
    tenantId: tenantId
    workloadName: workloadName
  }
}

module budget './modules/budget/main.bicep' = {
  scope: rg
  params: {
    actionGroupId: monitoring.outputs.actionGroupId
    apimResourceId: apim.outputs.apimResourceId
    budgetContactEmails: budgetContactEmails
    budgetMonthlyAmountUsd: budgetMonthlyAmountUsd
    budgetStartDate: budgetStartDate
    cosmosStateResourceId: cosmos.outputs.stateAccountResourceId
    environmentName: environmentName
    tags: tags
    workloadName: workloadName
  }
}

module rbac './modules/rbac/main.bicep' = {
  scope: rg
  params: {
    acrName: containerapps.outputs.acrName
    apimSystemPrincipalId: apim.outputs.apimSystemPrincipalId
    appInsightsName: monitoring.outputs.appInsightsName
    contentSafetyName: 'aacs-${workloadName}-${environmentName}-${primaryRegionShort}'
    docIntelligenceName: 'di-${workloadName}-${environmentName}-${primaryRegionShort}'
    foundryPrimaryName: foundry.outputs.foundryPrimaryName
    foundryProjectPrincipalId: foundry.outputs.foundryProjectPrincipalId
    foundrySecondaryName: shouldDeploySecondaryFoundry
      ? 'aif-${workloadName}-${environmentName}-${secondaryRegionShort}'
      : null
    hostedAgentPrincipalIds: hostedAgentPrincipalIds
    identities: identity.outputs.identities
    languageName: 'lang-${workloadName}-${environmentName}-${primaryRegionShort}'
    searchName: search.outputs.searchName
    searchSystemPrincipalId: search.outputs.searchSystemPrincipalId
    shouldDeploySecondaryFoundry: shouldDeploySecondaryFoundry
    speechName: 'spch-${workloadName}-${environmentName}-${primaryRegionShort}'
    storageName: containerapps.outputs.storageName
    webPubSubName: containerapps.outputs.webPubSubName
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('Name of the provisioned primary environment resource group.')
output resourceGroupName string = rg.name

@description('HTTPS URL of the governed APIM AI Gateway.')
output apimGatewayUrl string = apim.outputs.apimGatewayUrl

@description('Resource name of the APIM AI Gateway.')
output apimServiceName string = apim.outputs.apimName

@description('Primary Microsoft Foundry Project v2 endpoint.')
output foundryProjectEndpoint string = foundry.outputs.foundryProjectEndpoint

@description('HTTPS endpoint of cosmos-accel-state-*.')
output cosmosStateEndpoint string = cosmos.outputs.stateAccountEndpoint

@description('Account name of isolated cosmos-pii-vault-*.')
output cosmosPiiVaultAccountName string = cosmos.outputs.piiVaultAccountName

@description('HTTPS endpoint of Foundry IQ Azure AI Search.')
output searchEndpoint string = search.outputs.searchEndpoint

@description('Name of the RBAC-only Key Vault.')
output keyVaultName string = keyvault.outputs.keyVaultName

@description('Login server of the Azure Container Registry.')
output acrLoginServer string = containerapps.outputs.acrLoginServer

@description('FQDN of ca-finagent-app.')
output finagentAppFqdn string = containerapps.outputs.finagentAppFqdn

@description('FQDN of ca-deepresearch-app.')
output deepresearchAppFqdn string = containerapps.outputs.deepresearchAppFqdn

@description('FQDN of ca-advisor-app.')
output advisorAppFqdn string = containerapps.outputs.advisorAppFqdn
