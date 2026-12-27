metadata name = 'AI Accelerators Compute, Storage, ACR & Web PubSub Module'
metadata description = 'Provisions hardened Storage (1-day session-uploads purge), ACR, Web PubSub, ACA Environment, and 5 Container Apps via AVM.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags, WorkloadIdentityMap } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Optional ARM resource ID of snet-aca (10.20.0.0/23) when private networking is enabled.')
param acaSubnetResourceId string?

@description('Dev-only emergency override allowing external Container Apps ingress without Return401 EasyAuth (C-01). Must remain false in committed .bicepparam files and fails closed outside dev.')
param allowUnauthenticatedDevIngress bool = false

@description('APIM Entra audience URI injected into AUTH_AUDIENCES fallback.')
param apimGatewayAudience string

@description('Deterministic HTTPS URL of the APIM AI Gateway.')
param apimGatewayUrl string

@description('Application Insights OTLP connection string.')
@secure()
param appInsightsConnectionString string

@description('Container image reference used to bootstrap Container Apps before CI/CD pushes workload images.')
param bootstrapContainerImage string

@description('HTTPS document endpoint of cosmos-accel-state-*.')
param cosmosStateEndpoint string

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.azurecr.io Private DNS zone.')
param dnsZoneAcrId string?

@description('Optional ARM resource ID of privatelink.blob.core.windows.net Private DNS zone.')
param dnsZoneBlobId string?

@description('Optional ARM resource ID of privatelink.webpubsub.azure.com Private DNS zone.')
param dnsZoneWebPubSubId string?

@description('HTTPS endpoint of Azure Document Intelligence.')
param docIntelligenceEndpoint string

@description('Whether to attach Key Vault secretRef bindings on Container Apps (enable after out-of-band secret values are populated).')
param enableKeyVaultSecretRefs bool

@description('Optional Entra client ID enabling Container Apps EasyAuth Return401 validation.')
param entraAuthClientId string?

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Optional Microsoft Fabric capacity ID (ARM resource ID from deployFabricCapacity or SaaS/PP capacity GUID) injected as FABRIC_CAPACITY_ID on ca-finagent-app and ca-advisor-app.')
param fabricExistingCapacityId string = ''

@description('Optional Microsoft FabricIQ workspace GUID injected as FABRIC_WORKSPACE_ID on ca-finagent-app and ca-advisor-app.')
param fabricWorkspaceId string = ''

@description('Key Vault secret URI for fmp-api-key.')
param fmpSecretUri string

@description('Structured map of all workload managed identities.')
param identities WorkloadIdentityMap

@description('HTTPS endpoint of Azure AI Language PII.')
param languageEndpoint string

@description('Primary Azure region (eastus2).')
param location AllowedAzureLocation

@description('ARM resource ID of the Log Analytics workspace.')
param logAnalyticsResourceId string

@description('Entra audience URI for the internal Yahoo Finance MCP 2.x server.')
param mcpYahooAudience string

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('HTTPS endpoint of Azure AI Search.')
param searchEndpoint string

@description('HTTPS endpoint of Azure Speech.')
param speechEndpoint string

@description('Mandatory governance tags applied to Storage, ACR, Web PubSub, ACA Environment, and all Container Apps.')
param tags MandatoryResourceTags

@description('Key Vault secret URI for tavily-api-key.')
param tavilySecretUri string

@description('Microsoft Entra tenant ID.')
param tenantId string

@description('Optional ARM resource ID of the spoke VNet for linking the CAE Private DNS zone (H-13).')
param vnetResourceId string?

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 6)
var storageName string = take('st${workloadName}${environmentName}${regionShort}${uniqueSuffix}', 24)
var acrName string = take('acr${workloadName}${environmentName}${regionShort}${uniqueSuffix}', 50)
var webPubSubName string = 'wps-finagent-${environmentName}-${regionShort}-${uniqueSuffix}'
var caeName string = 'cae-${workloadName}-${environmentName}-${regionShort}'
var publicAccessMode 'Disabled' | 'Enabled' = deployPrivateNetworking ? 'Disabled' : 'Enabled'

var minReplicas int = environmentName == 'dev' ? 0 : 1
var maxReplicas int = environmentName == 'prod' ? 5 : 2

// C-01: Fail-closed EasyAuth & unauthenticated ingress guardrails
var validatedAllowUnauthDevIngress bool = allowUnauthenticatedDevIngress && environmentName != 'dev'
  ? fail('allowUnauthenticatedDevIngress cannot be true outside dev.')
  : allowUnauthenticatedDevIngress

var validatedEntraClientId string = environmentName != 'dev' && (empty(entraAuthClientId) || entraAuthClientId == '00000000-0000-0000-0000-000000000000')
  ? fail('entraAuthClientId is required in stg and prod to enforce Return401 EasyAuth.')
  : (entraAuthClientId ?? '')

var hasEasyAuth bool = !empty(validatedEntraClientId)
var allowExternalIngress bool = hasEasyAuth || (environmentName == 'dev' && validatedAllowUnauthDevIngress)
var authAudienceValue string = hasEasyAuth ? validatedEntraClientId : apimGatewayAudience

var easyAuthConfig = hasEasyAuth
  ? {
      platform: {
        enabled: true
      }
      globalValidation: {
        unauthenticatedClientAction: 'Return401'
        excludedPaths: [
          '/health'
          '/healthz'
          '/readiness'
        ]
      }
      identityProviders: {
        azureActiveDirectory: {
          enabled: true
          registration: {
            clientId: validatedEntraClientId
            openIdIssuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
          }
          validation: {
            allowedAudiences: [
              validatedEntraClientId
              'api://${validatedEntraClientId}'
            ]
          }
        }
      }
    }
  : null

var mcpEasyAuthConfig = {
  platform: {
    enabled: true
  }
  globalValidation: {
    unauthenticatedClientAction: 'Return401'
    excludedPaths: [
      '/health'
      '/healthz'
      '/readiness'
    ]
  }
  identityProviders: {
    azureActiveDirectory: {
      enabled: true
      registration: {
        clientId: hasEasyAuth ? validatedEntraClientId : identities.finagentMcp.clientId
        openIdIssuer: '${environment().authentication.loginEndpoint}${tenantId}/v2.0'
      }
      validation: {
        allowedAudiences: [
          mcpYahooAudience
          identities.finagentMcp.clientId
        ]
      }
    }
  }
}

var mcpVnetIpRestrictions = deployPrivateNetworking
  ? [
      {
        name: 'AllowApimSubnet'
        action: 'Allow'
        ipAddressRange: '10.20.2.0/26'
        description: 'Allow VNet-integrated APIM AI Gateway outbound traffic to internal MCP 2.x server (H-13).'
      }
      {
        name: 'AllowAcaSubnet'
        action: 'Allow'
        ipAddressRange: '10.20.0.0/23'
        description: 'Allow intra-environment Container Apps traffic.'
      }
    ]
  : []

// Live IQ integrations enabled in Caldova dev; fail-closed ('false') in stg/prod until DPO/compliance sign-off (COND-PRIV-05)
var liveIqFlagValue string = environmentName == 'dev' ? 'true' : 'false'

var fabricIqEnv = concat(
  !empty(fabricExistingCapacityId)
    ? [
        {
          name: 'FABRIC_CAPACITY_ID'
          value: fabricExistingCapacityId
        }
      ]
    : [],
  !empty(fabricWorkspaceId)
    ? [
        {
          name: 'FABRIC_WORKSPACE_ID'
          value: fabricWorkspaceId
        }
      ]
    : []
)

var sharedModelAndObsEnv = [
  {
    name: 'ACCEL_PROFILE'
    value: 'production'
  }
  {
    name: 'OBS_ENVIRONMENT'
    value: 'production'
  }
  {
    name: 'OBS_EXPORT_MODE'
    value: 'azure_monitor'
  }
  {
    name: 'OBS_EMIT_PSEUDONYMOUS_USER_ID'
    value: 'false'
  }
  {
    name: 'OBS_EMIT_QUERY_HMAC'
    value: 'false'
  }
  {
    name: 'AZURE_TENANT_ID'
    value: tenantId
  }
  {
    name: 'AUTH_AUDIENCES'
    value: authAudienceValue
  }
  {
    name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
    value: appInsightsConnectionString
  }
  {
    name: 'APIM_GATEWAY_URL'
    value: apimGatewayUrl
  }
  {
    name: 'COSMOS_ENDPOINT'
    value: cosmosStateEndpoint
  }
  {
    name: 'AZURE_SEARCH_ENDPOINT'
    value: searchEndpoint
  }
  {
    name: 'MODEL_PLANNER'
    value: 'gpt-5.4'
  }
  {
    name: 'MODEL_SPECIALIST'
    value: 'gpt-5.4'
  }
  {
    name: 'MODEL_SYNTHESIZER'
    value: 'gpt-5.6-sol'
  }
  {
    name: 'MODEL_FAST'
    value: 'gpt-5.4-mini'
  }
  {
    name: 'MODEL_ROUTER'
    value: 'model-router'
  }
  {
    name: 'MODEL_EMBEDDING'
    value: 'text-embedding-3-large'
  }
  {
    name: 'ALLOW_EXTERNAL_DATA_BOUNDARY'
    value: liveIqFlagValue
  }
  {
    name: 'FOUNDRY_IQ_REQUIRE_USER_ACL'
    value: 'true'
  }
  {
    name: 'IQ_FOUNDRY_ENABLED'
    value: liveIqFlagValue
  }
  {
    name: 'IQ_WEB_ENABLED'
    value: liveIqFlagValue
  }
  {
    name: 'IQ_WORK_ENABLED'
    value: liveIqFlagValue
  }
  {
    name: 'IQ_FABRIC_ENABLED'
    value: liveIqFlagValue
  }
  {
    name: 'IQ_WORK_BOUNDARY_SIGNOFF'
    value: liveIqFlagValue
  }
  {
    name: 'IQ_FABRIC_BOUNDARY_SIGNOFF'
    value: liveIqFlagValue
  }
  {
    name: 'FEATURE_HOSTED_AGENTS'
    value: 'false'
  }
]

/* ============================================================================
   1. Hardened Storage Account (Caldova Policies + 1-Day session-uploads Purge)
   ============================================================================ */

module storageAccount 'br/public:avm/res/storage/storage-account:0.33.4' = {
  params: {
    name: storageName
    location: location
    kind: 'StorageV2'
    skuName: environmentName == 'dev' ? 'Standard_LRS' : 'Standard_ZRS'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: publicAccessMode
    networkAcls: {
      bypass: 'AzureServices'
      defaultAction: deployPrivateNetworking ? 'Deny' : 'Allow'
    }
    blobServices: {
      containers: [
        {
          name: 'session-uploads'
          publicAccess: 'None'
        }
        {
          name: 'research-uploads'
          publicAccess: 'None'
        }
        {
          name: 'iq-sec-corpus'
          publicAccess: 'None'
        }
        {
          name: 'iq-playbooks'
          publicAccess: 'None'
        }
      ]
    }
    managementPolicyRules: [
      {
        name: 'PurgeSessionUploadsAfter1Day'
        enabled: true
        type: 'Lifecycle'
        definition: {
          actions: {
            baseBlob: {
              delete: {
                daysAfterModificationGreaterThan: 1
              }
            }
            snapshot: {
              delete: {
                daysAfterCreationGreaterThan: 1
              }
            }
          }
          filters: {
            blobTypes: [
              'blockBlob'
              'appendBlob'
            ]
            prefixMatch: [
              'session-uploads/'
            ]
          }
        }
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   2. Azure Container Registry (Premium, Admin Disabled)
   ============================================================================ */

module containerRegistry 'br/public:avm/res/container-registry/registry:0.13.3' = {
  params: {
    name: acrName
    location: location
    acrSku: 'Premium'
    acrAdminUserEnabled: false
    zoneRedundancy: environmentName == 'prod' ? 'Enabled' : 'Disabled'
    publicNetworkAccess: publicAccessMode
    roleAssignments: [
      {
        principalId: identities.finagent.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
      }
      {
        principalId: identities.finagentMcp.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
      }
      {
        principalId: identities.finagentM365.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
      }
      {
        principalId: identities.deepresearch.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
      }
      {
        principalId: identities.advisor.principalId
        principalType: 'ServicePrincipal'
        roleDefinitionIdOrName: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   3. Azure Web PubSub for finagent Streaming (Local Auth Disabled)
   ============================================================================ */

module webPubSub 'br/public:avm/res/signal-r-service/web-pub-sub:0.7.2' = {
  params: {
    name: webPubSubName
    location: location
    sku: (environmentName == 'dev' && !deployPrivateNetworking) ? 'Free_F1' : 'Standard_S1'
    capacity: 1
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   4. Container Apps Managed Environment (Keyless Azure Monitor Logs)
   ============================================================================ */

var workloadProfiles = environmentName == 'dev'
  ? [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  : [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
      {
        name: 'D4'
        workloadProfileType: 'D4'
        minimumCount: 1
        maximumCount: 3
      }
    ]

module cae 'br/public:avm/res/app/managed-environment:0.17.1' = {
  params: {
    name: caeName
    location: location
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
    diagnosticSettings: [
      {
        name: 'diag-cae-to-law'
        workspaceResourceId: logAnalyticsResourceId
      }
    ]
    infrastructureSubnetResourceId: deployPrivateNetworking ? acaSubnetResourceId : null
    internal: deployPrivateNetworking
    publicNetworkAccess: publicAccessMode
    zoneRedundant: environmentName == 'prod' && deployPrivateNetworking
    workloadProfiles: workloadProfiles
    tags: tags
    enableTelemetry: false
  }
}

// H-13: Dynamic defaultDomain Private DNS zone resolving internal CAE ILB staticIp across spoke VNet (including snet-apim)
module caePrivateDnsZone 'br/public:avm/res/network/private-dns-zone:0.8.1' = if (deployPrivateNetworking && !empty(vnetResourceId)) {
  params: {
    name: cae.outputs.defaultDomain
    location: 'global'
    tags: tags
    enableTelemetry: false
    virtualNetworkLinks: [
      {
        name: 'link-cae-${workloadName}-${environmentName}-${regionShort}'
        virtualNetworkResourceId: vnetResourceId!
        registrationEnabled: false
        tags: tags
      }
    ]
    a: [
      {
        name: '*'
        ttl: 300
        aRecords: [
          {
            ipv4Address: cae.outputs.staticIp!
          }
        ]
      }
      {
        name: '@'
        ttl: 300
        aRecords: [
          {
            ipv4Address: cae.outputs.staticIp!
          }
        ]
      }
    ]
  }
}

/* ============================================================================
   5. Five Workload Container Apps (C-01 EasyAuth Gate, M-06 ACR Pull, H-13 MCP)
   ============================================================================ */

module caFinagentApp 'br/public:avm/res/app/container-app:0.23.1' = {
  params: {
    name: 'ca-finagent-app-${environmentName}-${regionShort}'
    location: location
    environmentResourceId: cae.outputs.resourceId
    workloadProfileName: 'Consumption'
    ingressExternal: allowExternalIngress
    ingressTargetPort: 8000
    managedIdentities: {
      userAssignedResourceIds: [
        identities.finagent.id
      ]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: identities.finagent.id
      }
    ]
    authConfig: easyAuthConfig
    scaleSettings: {
      minReplicas: minReplicas
      maxReplicas: maxReplicas
    }
    secrets: enableKeyVaultSecretRefs
      ? [
          {
            name: 'fmp-api-key'
            keyVaultUrl: fmpSecretUri
            identity: identities.finagent.id
          }
        ]
      : []
    containers: [
      {
        name: 'finagent-app'
        image: bootstrapContainerImage
        resources: {
          cpu: json('1.0')
          memory: '2Gi'
        }
        env: concat(
          sharedModelAndObsEnv,
          [
            {
              name: 'AZURE_CLIENT_ID'
              value: identities.finagent.clientId
            }
            {
              name: 'WEBPUBSUB_ENDPOINT'
              value: 'https://${webPubSub.outputs.hostName}'
            }
            {
              name: 'AZURE_STORAGE_BLOB_URL'
              value: storageAccount.outputs.primaryBlobEndpoint
            }
            {
              name: 'REQUIRE_PLAN_APPROVAL'
              value: 'true'
            }
          ],
          fabricIqEnv,
          enableKeyVaultSecretRefs
            ? [
                {
                  name: 'FMP_API_KEY'
                  secretRef: 'fmp-api-key'
                }
              ]
            : []
        )
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

// H-13: On an internal: true CAE (publicNetworkAccess: 'Disabled'), ingressExternal: true publishes ONLY to the private VNet ILB
// so VNet-integrated APIM (10.20.2.0/26) can reach ca-finagent-mcp-yahoo without Envoy 404; ipSecurityRestrictions + Return401 lock it down.
module caFinagentMcpYahoo 'br/public:avm/res/app/container-app:0.23.1' = {
  params: {
    name: 'ca-finagent-mcp-yahoo-${environmentName}-${regionShort}'
    location: location
    environmentResourceId: cae.outputs.resourceId
    workloadProfileName: 'Consumption'
    ingressExternal: deployPrivateNetworking
    ingressTargetPort: 8000
    ipSecurityRestrictions: mcpVnetIpRestrictions
    managedIdentities: {
      userAssignedResourceIds: [
        identities.finagentMcp.id
      ]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: identities.finagentMcp.id
      }
    ]
    authConfig: mcpEasyAuthConfig
    scaleSettings: {
      minReplicas: minReplicas
      maxReplicas: maxReplicas
    }
    containers: [
      {
        name: 'finagent-mcp-yahoo'
        image: bootstrapContainerImage
        resources: {
          cpu: json('0.5')
          memory: '1Gi'
        }
        env: [
          {
            name: 'ACCEL_PROFILE'
            value: 'production'
          }
          {
            name: 'OBS_ENVIRONMENT'
            value: 'production'
          }
          {
            name: 'OBS_EXPORT_MODE'
            value: 'azure_monitor'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: identities.finagentMcp.clientId
          }
          {
            name: 'AZURE_TENANT_ID'
            value: tenantId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: appInsightsConnectionString
          }
        ]
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

module caFinagentM365 'br/public:avm/res/app/container-app:0.23.1' = {
  params: {
    name: 'ca-finagent-m365-${environmentName}-${regionShort}'
    location: location
    environmentResourceId: cae.outputs.resourceId
    workloadProfileName: 'Consumption'
    ingressExternal: allowExternalIngress
    ingressTargetPort: 3978
    managedIdentities: {
      userAssignedResourceIds: [
        identities.finagentM365.id
      ]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: identities.finagentM365.id
      }
    ]
    authConfig: easyAuthConfig
    scaleSettings: {
      minReplicas: minReplicas
      maxReplicas: maxReplicas
    }
    containers: [
      {
        name: 'finagent-m365'
        image: bootstrapContainerImage
        resources: {
          cpu: json('0.5')
          memory: '1Gi'
        }
        env: concat(sharedModelAndObsEnv, [
          {
            name: 'AZURE_CLIENT_ID'
            value: identities.finagentM365.clientId
          }
          {
            name: 'M365_ALLOW_DEV_AUTO_APPROVE'
            value: 'false'
          }
        ])
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

module caDeepresearchApp 'br/public:avm/res/app/container-app:0.23.1' = {
  params: {
    name: 'ca-deepresearch-app-${environmentName}-${regionShort}'
    location: location
    environmentResourceId: cae.outputs.resourceId
    workloadProfileName: environmentName == 'dev' ? 'Consumption' : 'D4'
    ingressExternal: allowExternalIngress
    ingressTargetPort: 8000
    managedIdentities: {
      userAssignedResourceIds: [
        identities.deepresearch.id
      ]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: identities.deepresearch.id
      }
    ]
    authConfig: easyAuthConfig
    scaleSettings: {
      minReplicas: minReplicas
      maxReplicas: maxReplicas
    }
    secrets: enableKeyVaultSecretRefs
      ? [
          {
            name: 'tavily-api-key'
            keyVaultUrl: tavilySecretUri
            identity: identities.deepresearch.id
          }
        ]
      : []
    containers: [
      {
        name: 'deepresearch-app'
        image: bootstrapContainerImage
        resources: {
          cpu: json('2.0')
          memory: '4Gi'
        }
        env: concat(
          sharedModelAndObsEnv,
          [
            {
              name: 'AZURE_CLIENT_ID'
              value: identities.deepresearch.clientId
            }
            {
              name: 'AZURE_STORAGE_BLOB_URL'
              value: storageAccount.outputs.primaryBlobEndpoint
            }
            {
              name: 'DOCUMENT_INTELLIGENCE_ENDPOINT'
              value: docIntelligenceEndpoint
            }
            {
              name: 'IQ_WEB_FALLBACK'
              value: 'none'
            }
          ],
          enableKeyVaultSecretRefs
            ? [
                {
                  name: 'TAVILY_API_KEY'
                  secretRef: 'tavily-api-key'
                }
              ]
            : []
        )
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

module caAdvisorApp 'br/public:avm/res/app/container-app:0.23.1' = {
  params: {
    name: 'ca-advisor-app-${environmentName}-${regionShort}'
    location: location
    environmentResourceId: cae.outputs.resourceId
    workloadProfileName: environmentName == 'dev' ? 'Consumption' : 'D4'
    ingressExternal: allowExternalIngress
    ingressTargetPort: 8000
    stickySessionsAffinity: 'sticky'
    managedIdentities: {
      userAssignedResourceIds: [
        identities.advisor.id
      ]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: identities.advisor.id
      }
    ]
    authConfig: easyAuthConfig
    scaleSettings: {
      minReplicas: minReplicas
      maxReplicas: maxReplicas
    }
    containers: [
      {
        name: 'advisor-app'
        image: bootstrapContainerImage
        resources: {
          cpu: json('1.0')
          memory: '2Gi'
        }
        env: concat(
          sharedModelAndObsEnv,
          [
            {
              name: 'AZURE_CLIENT_ID'
              value: identities.advisor.clientId
            }
            {
              name: 'SPEECH_ENDPOINT'
              value: speechEndpoint
            }
            {
              name: 'LANGUAGE_ENDPOINT'
              value: languageEndpoint
            }
            {
              name: 'COMPLIANCE_MODE_ENABLED'
              value: 'true'
            }
            {
              name: 'REQUIRE_RECOMMENDATION_APPROVAL'
              value: 'true'
            }
          ],
          fabricIqEnv
        )
      }
    ]
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   6. Optional Private Endpoints for Storage, ACR & Web PubSub (AVM 0.12.2)
   ============================================================================ */

module peStorageBlob 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneBlobId)) {
  params: {
    name: 'pe-blob-${workloadName}-${environmentName}-${regionShort}'
    location: location
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${storageName}'
        properties: {
          privateLinkServiceId: storageAccount.outputs.resourceId
          groupIds: [
            'blob'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-blob-core-windows-net'
          privateDnsZoneResourceId: dnsZoneBlobId!
        }
      ]
    }
  }
}

module peAcr 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneAcrId)) {
  params: {
    name: 'pe-acr-${workloadName}-${environmentName}-${regionShort}'
    location: location
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${acrName}'
        properties: {
          privateLinkServiceId: containerRegistry.outputs.resourceId
          groupIds: [
            'registry'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-azurecr-io'
          privateDnsZoneResourceId: dnsZoneAcrId!
        }
      ]
    }
  }
}

module peWebPubSub 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneWebPubSubId)) {
  params: {
    name: 'pe-wps-${workloadName}-${environmentName}-${regionShort}'
    location: location
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${webPubSubName}'
        properties: {
          privateLinkServiceId: webPubSub.outputs.resourceId
          groupIds: [
            'webpubsub'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-webpubsub-azure-com'
          privateDnsZoneResourceId: dnsZoneWebPubSubId!
        }
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the hardened Storage Account.')
output storageResourceId string = storageAccount.outputs.resourceId

@description('Resource name of the Storage Account.')
output storageName string = storageAccount.outputs.name

@description('Primary Blob endpoint of the Storage Account.')
output storageBlobEndpoint string = storageAccount.outputs.primaryBlobEndpoint

@description('ARM resource ID of the Azure Container Registry.')
output acrResourceId string = containerRegistry.outputs.resourceId

@description('Resource name of the Azure Container Registry.')
output acrName string = containerRegistry.outputs.name

@description('Login server FQDN of the Azure Container Registry.')
output acrLoginServer string = containerRegistry.outputs.loginServer

@description('ARM resource ID of Azure Web PubSub.')
output webPubSubResourceId string = webPubSub.outputs.resourceId

@description('Resource name of Azure Web PubSub.')
output webPubSubName string = webPubSub.outputs.name

@description('Hostname of Azure Web PubSub.')
output webPubSubHostName string = webPubSub.outputs.hostName

@description('ARM resource ID of the Container Apps Environment.')
output caeResourceId string = cae.outputs.resourceId

@description('Default domain of the Container Apps Environment.')
output caeDefaultDomain string = cae.outputs.defaultDomain

@description('FQDN of ca-finagent-app.')
output finagentAppFqdn string = caFinagentApp.outputs.fqdn

@description('Internal HTTPS Streamable HTTP MCP 2.x URL for ca-finagent-mcp-yahoo.')
output mcpYahooInternalUrl string = 'https://${caFinagentMcpYahoo.outputs.fqdn}/mcp'

@description('FQDN of ca-finagent-m365.')
output finagentM365Fqdn string = caFinagentM365.outputs.fqdn

@description('FQDN of ca-deepresearch-app.')
output deepresearchAppFqdn string = caDeepresearchApp.outputs.fqdn

@description('FQDN of ca-advisor-app.')
output advisorAppFqdn string = caAdvisorApp.outputs.fqdn
