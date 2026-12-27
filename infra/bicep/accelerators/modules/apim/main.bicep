metadata name = 'AI Accelerators APIM AI Gateway & Managed Redis Module'
metadata description = 'Deploys StandardV2 APIM AI Gateway, optional Managed Redis (Balanced_B1 RediSearch), circuit-broken stateless pool, sticky project backend, and S-02/S-13/S-25 XML policies.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags, WorkloadIdentityMap } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Entra audience URI expected on inbound APIM gateway tokens.')
param apimGatewayAudience string

@description('Administrator notification email for the APIM instance.')
param apimPublisherEmail string

@description('Publisher organization name for the APIM instance.')
param apimPublisherName string

@description('Deterministic APIM service name.')
param apimServiceName string

@description('APIM SKU tier (StandardV2 confirmed for dev and prod default per D15).')
param apimSkuName 'StandardV2' | 'PremiumV2'

@description('Optional ARM resource ID of snet-apim (10.20.2.0/26) for VNet integration.')
param apimSubnetResourceId string?

@description('Application Insights connection string for Entra/UAMI-authenticated APIM logger (M-07).')
@secure()
param appInsightsConnectionString string

@description('ARM resource ID of the workspace-linked Application Insights component.')
param appInsightsResourceId string

@description('HTTPS endpoint of Azure AI Content Safety.')
param contentSafetyEndpoint string

@description('Whether to provision Azure Managed Redis (Balanced_B1 with RediSearch) for opt-in semantic caching.')
param deployManagedRedis bool

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.redisenterprise.cache.azure.net Private DNS zone.')
param dnsZoneRedisId string?

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Primary Foundry OpenAI endpoint URI (for embeddings-backend).')
param foundryPrimaryOpenAiEndpoint string

@description('Primary Foundry Services v2 base URI.')
param foundryPrimaryServicesEndpoint string

@description('Primary Foundry Project v2 API endpoint URI.')
param foundryProjectEndpoint string

@description('Optional Secondary Foundry Services v2 base URI in westcentralus for Priority-2 stateless failover.')
param foundrySecondaryServicesEndpoint string?

@description('Optional Entra client ID for opt-in Hosted Agents mapped to accelApp=hosted.')
param hostedAgentsClientId string?

@description('Structured map of workload and gateway managed identities.')
param identities WorkloadIdentityMap

@description('Primary Azure region (eastus2).')
param location AllowedAzureLocation

@description('Entra audience URI for the internal Yahoo Finance MCP 2.x server.')
param mcpYahooAudience string

@description('Internal HTTPS URL of ca-finagent-mcp-yahoo Streamable HTTP endpoint.')
param mcpYahooBackendUrl string

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Policy-allowed Azure region for Azure Managed Redis (defaults to location; set to westcentralus when eastus2 capacity is exhausted while keeping peRedis in primary location).')
param redisLocation AllowedAzureLocation = location

@description('Short region token used in the Managed Redis resource name (for example wcus).')
param redisRegionShort string = regionShort

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('Mandatory governance tags applied to APIM and Managed Redis.')
param tags MandatoryResourceTags

@description('Microsoft Entra tenant ID for validate-azure-ad-token.')
param tenantId string

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 5)
var redisName string = 'redis-${workloadName}-${environmentName}-${redisRegionShort}-${uniqueSuffix}'
var useVnet bool = deployPrivateNetworking && !empty(apimSubnetResourceId)
var vnetType string = useVnet ? (apimSkuName == 'PremiumV2' ? 'Internal' : 'External') : 'None'

var circuitBreakerRules = [
  {
    name: 'foundry-429-5xx-trip'
    acceptRetryAfter: true
    tripDuration: 'PT1M'
    failureCondition: {
      count: 3
      interval: 'PT1M'
      statusCodeRanges: [
        {
          min: 429
          max: 429
        }
        {
          min: 500
          max: 599
        }
      ]
    }
  }
]

/* ============================================================================
   1. Optional Azure Managed Redis (Balanced_B1 + RediSearch at Creation)
   ============================================================================ */

#disable-next-line BCP081
module managedRedis 'br/public:avm/res/cache/redis-enterprise:0.6.0' = if (deployManagedRedis) {
  params: {
    name: redisName
    location: redisLocation
    skuName: 'Balanced_B1'
    highAvailability: environmentName == 'prod' ? 'Enabled' : 'Disabled'
    minimumTlsVersion: '1.2'
    publicNetworkAccess: deployPrivateNetworking ? 'Disabled' : 'Enabled'
    database: {
      name: 'default'
      accessKeysAuthentication: 'Disabled'
      clientProtocol: 'Encrypted'
      clusteringPolicy: 'EnterpriseCluster'
      evictionPolicy: 'NoEviction'
      port: 10000
      modules: [
        {
          name: 'RediSearch'
        }
      ]
      accessPolicyAssignments: [
        {
          accessPolicyName: 'default'
          userObjectId: identities.apim.principalId
        }
      ]
    }
    tags: tags
    enableTelemetry: false
  }
}

module peRedis 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployManagedRedis && deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneRedisId)) {
  params: {
    name: 'pe-redis-${workloadName}-${environmentName}-${regionShort}'
    location: location
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${redisName}'
        properties: {
          privateLinkServiceId: managedRedis!.outputs.resourceId
          groupIds: [
            'redisEnterprise'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-redisenterprise-cache-azure-net'
          privateDnsZoneResourceId: dnsZoneRedisId!
        }
      ]
    }
  }
}

/* ============================================================================
   2. Azure API Management Service (StandardV2 / PremiumV2, System + User MI)
   ============================================================================ */

resource apimService 'Microsoft.ApiManagement/service@2024-05-01' = {
  name: apimServiceName
  location: location
  tags: tags
  sku: {
    name: apimSkuName
    capacity: 1
  }
  identity: {
    type: 'SystemAssigned, UserAssigned'
    userAssignedIdentities: {
      '${identities.apim.id}': {}
    }
  }
  properties: {
    publisherEmail: apimPublisherEmail
    publisherName: apimPublisherName
    publicNetworkAccess: deployPrivateNetworking && apimSkuName == 'PremiumV2' ? 'Disabled' : 'Enabled'
    virtualNetworkType: vnetType
    virtualNetworkConfiguration: useVnet
      ? {
          subnetResourceId: apimSubnetResourceId!
        }
      : null
  }
}

/* ============================================================================
   3. Application Insights Logger & Custom Metrics Diagnostics
   ============================================================================ */

resource apimAppInsightsLogger 'Microsoft.ApiManagement/service/loggers@2024-05-01' = {
  parent: apimService
  name: 'appinsights-logger'
  properties: {
    loggerType: 'applicationInsights'
    description: 'Keyless Entra User-Assigned Managed Identity Application Insights logger (M-07; disableLocalAuth=true).'
    resourceId: appInsightsResourceId
    credentials: {
      connectionString: appInsightsConnectionString
      identityClientId: identities.apim.clientId
    }
  }
}

resource apimDiagnostics 'Microsoft.ApiManagement/service/diagnostics@2024-05-01' = {
  parent: apimService
  name: 'applicationinsights'
  properties: {
    alwaysLog: 'allErrors'
    loggerId: apimAppInsightsLogger.id
    metrics: true
    httpCorrelationProtocol: 'W3C'
    sampling: {
      samplingType: 'fixed'
      percentage: 100
    }
  }
}

/* ============================================================================
   4. Non-Secret Named Values (Policy Configuration & S-02 App Allowlist)
   ============================================================================ */

var namedValuesList = [
  {
    name: 'entra-tenant-id'
    value: tenantId
  }
  {
    name: 'apim-gateway-audience'
    value: apimGatewayAudience
  }
  {
    name: 'apim-gateway-audience-guid'
    value: replace(apimGatewayAudience, 'api://', '')
  }
  {
    name: 'mcp-yahoo-audience'
    value: mcpYahooAudience
  }
  {
    name: 'mcp-yahoo-audience-guid'
    value: replace(mcpYahooAudience, 'api://', '')
  }
  {
    name: 'uami-apim-client-id'
    value: identities.apim.clientId
  }
  {
    name: 'semantic-cache-enabled'
    value: deployManagedRedis ? 'true' : 'false'
  }
  {
    name: 'finagent-client-id'
    value: identities.finagent.clientId
  }
  {
    name: 'finagent-m365-client-id'
    value: identities.finagentM365.clientId
  }
  {
    name: 'deepresearch-client-id'
    value: identities.deepresearch.clientId
  }
  {
    name: 'advisor-client-id'
    value: identities.advisor.clientId
  }
  {
    name: 'eval-client-id'
    value: identities.eval.clientId
  }
  {
    name: 'hosted-agents-client-id'
    value: hostedAgentsClientId ?? 'unconfigured-hosted-agents-app'
  }
]

resource apimNamedValues 'Microsoft.ApiManagement/service/namedValues@2024-05-01' = [
  for nv in namedValuesList: {
    parent: apimService
    name: nv.name
    properties: {
      displayName: nv.name
      value: nv.value
      secret: false
    }
  }
]

/* ============================================================================
   5. External Cache Binding (Managed Redis RediSearch)
   ============================================================================ */

resource apimExternalCache 'Microsoft.ApiManagement/service/caches@2024-05-01' = if (deployManagedRedis) {
  parent: apimService
  name: 'default'
  properties: {
    description: 'Azure Managed Redis RediSearch semantic cache (keyless Entra auth).'
    connectionString: '${managedRedis!.outputs.hostName}:10000,ssl=True,abortConnect=False'
    useFromLocation: 'default'
    resourceId: '${endsWith(environment().resourceManager, '/') ? substring(environment().resourceManager, 0, max(0, length(environment().resourceManager) - 1)) : environment().resourceManager}${managedRedis!.outputs.resourceId}'
  }
}

/* ============================================================================
   6. Backends & Stateless Circuit-Broken Inference Pool
   ============================================================================ */

var normalizedPrimaryOpenAiUrl string = endsWith(foundryPrimaryOpenAiEndpoint, '/')
  ? substring(foundryPrimaryOpenAiEndpoint, 0, max(0, length(foundryPrimaryOpenAiEndpoint) - 1))
  : foundryPrimaryOpenAiEndpoint

var normalizedPrimaryServicesUrl string = endsWith(foundryPrimaryServicesEndpoint, '/')
  ? substring(foundryPrimaryServicesEndpoint, 0, max(0, length(foundryPrimaryServicesEndpoint) - 1))
  : foundryPrimaryServicesEndpoint

var secondaryOpenAiBaseUrl string = !empty(foundrySecondaryServicesEndpoint)
  ? replace(
      endsWith(foundrySecondaryServicesEndpoint!, '/')
        ? substring(foundrySecondaryServicesEndpoint!, 0, max(0, length(foundrySecondaryServicesEndpoint!) - 1))
        : foundrySecondaryServicesEndpoint!,
      '.services.ai.azure.com',
      '.openai.azure.com'
    )
  : ''

// Route /foundry/api/projects/{projectName}/{*rest} cleanly to https://<account>.services.ai.azure.com/api/projects/{projectName}/{*rest} without duplicating {projectName}
var foundryProjectsBaseUrl string = contains(foundryProjectEndpoint, '/api/projects/')
  ? '${normalizedPrimaryServicesUrl}/api/projects'
  : foundryProjectEndpoint

resource foundryPriBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'foundry-pri-backend'
  properties: {
    title: 'Primary Microsoft Foundry OpenAI (eastus2 — deployments & v1)'
    protocol: 'http'
    url: '${normalizedPrimaryOpenAiUrl}/openai'
    circuitBreaker: {
      rules: circuitBreakerRules
    }
  }
}

resource foundrySecBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = if (!empty(foundrySecondaryServicesEndpoint)) {
  parent: apimService
  name: 'foundry-sec-backend'
  properties: {
    title: 'Secondary Microsoft Foundry OpenAI Failover (westcentralus — deployments & v1)'
    protocol: 'http'
    url: '${secondaryOpenAiBaseUrl}/openai'
    circuitBreaker: {
      rules: circuitBreakerRules
    }
  }
}

var poolServices = !empty(foundrySecondaryServicesEndpoint)
  ? [
      {
        id: foundryPriBackend.id
        priority: 1
        weight: 100
      }
      {
        id: foundrySecBackend.id
        priority: 2
        weight: 100
      }
    ]
  : [
      {
        id: foundryPriBackend.id
        priority: 1
        weight: 100
      }
    ]

resource foundryInferencePool 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'foundry-inference-pool'
  #disable-next-line BCP035
  properties: {
    title: 'Stateless Foundry OpenAI Inference Pool'
    description: 'Priority-weighted stateless Foundry OpenAI backend pool (.openai.azure.com/openai) supporting both /deployments/* and /v1/* with 429/5xx circuit-breaker failover.'
    type: 'Pool'
    pool: {
      services: poolServices
    }
  }
}

resource foundryProjectBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'foundry-project-backend'
  properties: {
    title: 'Sticky Primary Foundry Project v2 Plane (No Cross-Region Hop)'
    protocol: 'http'
    url: foundryProjectsBaseUrl
  }
}

var normalizedContentSafetyUrl string = endsWith(contentSafetyEndpoint, '/')
  ? substring(contentSafetyEndpoint, 0, max(0, length(contentSafetyEndpoint) - 1))
  : contentSafetyEndpoint

resource contentSafetyBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'content-safety-backend'
  properties: {
    title: 'Azure AI Content Safety Prompt Shield Backend'
    description: 'Keyless Managed Identity authenticated Content Safety backend (H-09; disableLocalAuth=true).'
    protocol: 'http'
    url: normalizedContentSafetyUrl
    tls: {
      validateCertificateChain: true
      validateCertificateName: true
    }
    credentials: {
      #disable-next-line BCP037
      managedIdentity: {
        clientId: identities.apim.clientId
        resource: 'https://cognitiveservices.azure.com'
      }
    }
  }
}

resource embeddingsBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'embeddings-backend'
  properties: {
    title: 'Primary Foundry text-embedding-3-large Semantic Cache Backend'
    protocol: 'http'
    url: '${normalizedPrimaryOpenAiUrl}/openai/deployments/text-embedding-3-large/embeddings'
  }
}

resource mcpYahooBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apimService
  name: 'mcp-yahoo-backend'
  properties: {
    title: 'Internal Yahoo Finance Streamable HTTP MCP 2.x Server'
    protocol: 'http'
    url: mcpYahooBackendUrl
  }
}

/* ============================================================================
   7. APIs, Wildcard Operations & Governed XML Policies
   ============================================================================ */

var httpMethods string[] = [
  'GET'
  'POST'
  'PUT'
  'DELETE'
]

resource apiFoundryOpenAiV1 'Microsoft.ApiManagement/service/apis@2024-05-01' = {
  parent: apimService
  name: 'foundry-openai-v1'
  properties: {
    displayName: 'Foundry OpenAI Stateless Gateway (Deployments & v1)'
    path: 'foundry/openai'
    protocols: [
      'https'
    ]
    subscriptionRequired: false
  }
}

resource opsFoundryOpenAiV1 'Microsoft.ApiManagement/service/apis/operations@2024-05-01' = [
  for method in httpMethods: {
    parent: apiFoundryOpenAiV1
    name: 'wildcard-${toLower(method)}'
    properties: {
      displayName: '${method} /*'
      method: method
      urlTemplate: '/{*path}'
      templateParameters: [
        {
          name: 'path'
          type: 'string'
          required: false
        }
      ]
    }
  }
]

resource policyFoundryOpenAiV1 'Microsoft.ApiManagement/service/apis/policies@2024-05-01' = {
  parent: apiFoundryOpenAiV1
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: loadTextContent('./policies/foundry-openai-v1.policy.xml')
  }
  dependsOn: [
    apimNamedValues
    foundryInferencePool
    contentSafetyBackend
    embeddingsBackend
  ]
}

resource apiFoundryProjectsV2 'Microsoft.ApiManagement/service/apis@2024-05-01' = {
  parent: apimService
  name: 'foundry-projects-v2'
  properties: {
    displayName: 'Foundry Projects v2 Stateful Gateway'
    path: 'foundry/api/projects'
    protocols: [
      'https'
    ]
    subscriptionRequired: false
  }
}

resource opsFoundryProjectsV2 'Microsoft.ApiManagement/service/apis/operations@2024-05-01' = [
  for method in httpMethods: {
    parent: apiFoundryProjectsV2
    name: 'wildcard-${toLower(method)}'
    properties: {
      displayName: '${method} /*'
      method: method
      urlTemplate: '/{*path}'
      templateParameters: [
        {
          name: 'path'
          type: 'string'
          required: false
        }
      ]
    }
  }
]

resource policyFoundryProjectsV2 'Microsoft.ApiManagement/service/apis/policies@2024-05-01' = {
  parent: apiFoundryProjectsV2
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: loadTextContent('./policies/foundry-projects-v2.policy.xml')
  }
  dependsOn: [
    apimNamedValues
    foundryProjectBackend
    contentSafetyBackend
  ]
}

resource apiMcpGateway 'Microsoft.ApiManagement/service/apis@2024-05-01' = {
  parent: apimService
  name: 'mcp-tools-gateway'
  properties: {
    displayName: 'MCP 2.x Streamable HTTP Tools Gateway'
    path: 'mcp/yahoo'
    protocols: [
      'https'
    ]
    subscriptionRequired: false
  }
}

resource opsMcpGateway 'Microsoft.ApiManagement/service/apis/operations@2024-05-01' = [
  for method in [
    'GET'
    'POST'
    'DELETE'
  ]: {
    parent: apiMcpGateway
    name: 'mcp-${toLower(method)}'
    properties: {
      displayName: '${method} /mcp'
      method: method
      urlTemplate: '/{*path}'
      templateParameters: [
        {
          name: 'path'
          type: 'string'
          required: false
        }
      ]
    }
  }
]

resource policyMcpGateway 'Microsoft.ApiManagement/service/apis/policies@2024-05-01' = {
  parent: apiMcpGateway
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: loadTextContent('./policies/mcp-gateway.policy.xml')
  }
  dependsOn: [
    apimNamedValues
    mcpYahooBackend
    contentSafetyBackend
  ]
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the Azure API Management AI Gateway.')
output apimResourceId string = apimService.id

@description('Resource name of the Azure API Management service.')
output apimName string = apimService.name

@description('HTTPS gateway base URL of the Azure API Management instance.')
output apimGatewayUrl string = apimService.properties.gatewayUrl

@description('System-Assigned Managed Identity principal ID of APIM (required for embeddings-backend-auth=system-assigned).')
output apimSystemPrincipalId string = apimService.identity.principalId

@description('Optional ARM resource ID of Azure Managed Redis when deployManagedRedis is true.')
output redisResourceId string? = deployManagedRedis ? managedRedis!.outputs.resourceId : null

@description('Optional hostname of Azure Managed Redis when deployManagedRedis is true.')
output redisHostName string? = deployManagedRedis ? managedRedis!.outputs.hostName : null
