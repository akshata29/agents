metadata name = 'AI Accelerators Microsoft Foundry v2 & Domain AI Services Module'
metadata description = 'Provisions AIServices Foundry v2 + Project v2 + 5 GlobalStandard GA GPT-5.x/Router/Embedding deployments, Content Safety, Speech, Language, Doc Intelligence, and gated WebIQ.'

import { AllowedAzureLocation, EnvironmentTier, FoundryModelDeployment, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.cognitiveservices.azure.com Private DNS zone.')
param dnsZoneCognitiveServicesId string?

@description('Optional ARM resource ID of privatelink.openai.azure.com Private DNS zone.')
param dnsZoneFoundryOpenAiId string?

@description('Optional ARM resource ID of privatelink.services.ai.azure.com Private DNS zone.')
param dnsZoneFoundryServicesId string?

@description('Opt-in flag for preview Microsoft.WebIQ/accounts@2026-06-01-preview (must remain false until D2 + H-6).')
param enableWebIq bool

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Optional ARM resource ID of snet-foundry-agents (10.20.3.0/24) for immutable Foundry agent network injection.')
param foundryAgentsSubnetResourceId string?

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Primary policy-allowed Azure region (eastus2).')
param primaryLocation AllowedAzureLocation

@description('Short region token for primary region (eus2).')
param primaryRegionShort string

@description('Secondary policy-allowed failover region (westcentralus).')
param secondaryLocation AllowedAzureLocation

@description('Short region token for secondary region (wcus).')
param secondaryRegionShort string

@description('Whether to provision the secondary Foundry failover account in westcentralus (stg/prod).')
param shouldDeploySecondaryFoundry bool

@description('Mandatory governance tags applied to every AI account and child project.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables — 5 Live-Verified eastus2 GlobalStandard GA Model Deployments (D5)
   ============================================================================ */

var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 5)
var publicAccessMode 'Disabled' | 'Enabled' = deployPrivateNetworking ? 'Disabled' : 'Enabled'

var foundryPrimaryName string = 'aif-${workloadName}-${environmentName}-${primaryRegionShort}'
var foundrySecondaryName string = 'aif-${workloadName}-${environmentName}-${secondaryRegionShort}'
var foundryProjectName string = 'proj-${workloadName}-${environmentName}-${primaryRegionShort}'
var contentSafetyName string = 'aacs-${workloadName}-${environmentName}-${primaryRegionShort}'
var speechName string = 'spch-${workloadName}-${environmentName}-${primaryRegionShort}'
var languageName string = 'lang-${workloadName}-${environmentName}-${primaryRegionShort}'
var docIntelName string = 'di-${workloadName}-${environmentName}-${primaryRegionShort}'

var verifiedModelDeployments FoundryModelDeployment[] = [
  {
    name: 'gpt-5.4'
    modelName: 'gpt-5.4'
    modelVersion: '2026-03-05'
    modelFormat: 'OpenAI'
    skuName: 'GlobalStandard'
    capacity: 100
  }
  {
    name: 'gpt-5.6-sol'
    modelName: 'gpt-5.6-sol'
    modelVersion: '2026-07-09'
    modelFormat: 'OpenAI'
    skuName: 'GlobalStandard'
    capacity: 100
  }
  {
    name: 'gpt-5.4-mini'
    modelName: 'gpt-5.4-mini'
    modelVersion: '2026-03-17'
    modelFormat: 'OpenAI'
    skuName: 'GlobalStandard'
    capacity: 200
  }
  {
    name: 'model-router'
    modelName: 'model-router'
    modelVersion: '2025-11-18'
    modelFormat: 'OpenAI'
    skuName: 'GlobalStandard'
    capacity: 100
  }
  {
    name: 'text-embedding-3-large'
    modelName: 'text-embedding-3-large'
    modelVersion: '1'
    modelFormat: 'OpenAI'
    skuName: 'GlobalStandard'
    capacity: 50
  }
]

var avmDeployments = [
  for dep in verifiedModelDeployments: {
    name: dep.name
    model: {
      format: dep.modelFormat
      name: dep.modelName
      version: dep.modelVersion
    }
    sku: {
      name: dep.skuName
      capacity: dep.capacity
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
]

/* ============================================================================
   1. Primary Microsoft Foundry v2 Account & Project (eastus2)
   ============================================================================ */

module foundryPrimary 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  params: {
    name: foundryPrimaryName
    kind: 'AIServices'
    sku: 'S0'
    location: primaryLocation
    allowProjectManagement: true
    customSubDomainName: '${foundryPrimaryName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    networkInjections: deployPrivateNetworking && !empty(foundryAgentsSubnetResourceId)
      ? {
          scenario: 'agent'
          subnetResourceId: foundryAgentsSubnetResourceId!
          useMicrosoftManagedNetwork: false
        }
      : null
    managedIdentities: {
      systemAssigned: true
    }
    deployments: avmDeployments
    tags: tags
    enableTelemetry: false
  }
}

resource existingFoundryPrimary 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryPrimaryName
}

resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: existingFoundryPrimary
  name: foundryProjectName
  location: primaryLocation
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: 'AI Accelerators Foundry Project (${environmentName})'
    description: 'Governed Microsoft Foundry v2 project for finagent, deep_research, advisor, and patterns.'
  }
  dependsOn: [
    foundryPrimary
  ]
}

/* ============================================================================
   2. Secondary Microsoft Foundry Failover Account (westcentralus — stg/prod)
   ============================================================================ */

module foundrySecondary 'br/public:avm/res/cognitive-services/account:0.19.3' = if (shouldDeploySecondaryFoundry) {
  params: {
    name: foundrySecondaryName
    kind: 'AIServices'
    sku: 'S0'
    location: secondaryLocation
    allowProjectManagement: false
    customSubDomainName: '${foundrySecondaryName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    managedIdentities: {
      systemAssigned: true
    }
    deployments: avmDeployments
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   3. Domain AI Services (Content Safety, Speech, Language PII, Doc Intelligence)
   ============================================================================ */

module contentSafety 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  params: {
    name: contentSafetyName
    kind: 'ContentSafety'
    sku: 'S0'
    location: primaryLocation
    customSubDomainName: '${contentSafetyName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    managedIdentities: {
      systemAssigned: true
    }
    tags: tags
    enableTelemetry: false
  }
}

module speechAccount 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  params: {
    name: speechName
    kind: 'SpeechServices'
    sku: 'S0'
    location: primaryLocation
    customSubDomainName: '${speechName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    managedIdentities: {
      systemAssigned: true
    }
    tags: tags
    enableTelemetry: false
  }
}

module languageAccount 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  params: {
    name: languageName
    kind: 'TextAnalytics'
    sku: 'S'
    location: primaryLocation
    customSubDomainName: '${languageName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    managedIdentities: {
      systemAssigned: true
    }
    tags: tags
    enableTelemetry: false
  }
}

module docIntelligenceAccount 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  params: {
    name: docIntelName
    kind: 'FormRecognizer'
    sku: 'S0'
    location: primaryLocation
    customSubDomainName: '${docIntelName}-${uniqueSuffix}'
    disableLocalAuth: true
    publicNetworkAccess: publicAccessMode
    managedIdentities: {
      systemAssigned: true
    }
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   4. Opt-In Microsoft Web IQ Account (AVM Portfolio Gap — Gated by enableWebIq)
   ============================================================================ */

#disable-next-line BCP081
resource webIqAccount 'Microsoft.WebIQ/accounts@2026-06-01-preview' = if (enableWebIq) {
  name: 'webiq-${workloadName}-${environmentName}'
  location: 'global'
  kind: 'WebIQ.Grounding'
  sku: {
    name: 'G3'
  }
  tags: tags
  properties: {}
}

/* ============================================================================
   5. Optional Private Endpoints for Foundry & Content Safety (AVM 0.12.2)
   ============================================================================ */

module peFoundryPrimary 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneFoundryServicesId) && !empty(dnsZoneFoundryOpenAiId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-aif-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${foundryPrimaryName}'
        properties: {
          privateLinkServiceId: foundryPrimary.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-services-ai-azure-com'
          privateDnsZoneResourceId: dnsZoneFoundryServicesId!
        }
        {
          name: 'privatelink-openai-azure-com'
          privateDnsZoneResourceId: dnsZoneFoundryOpenAiId!
        }
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

module peContentSafety 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-aacs-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${contentSafetyName}'
        properties: {
          privateLinkServiceId: contentSafety.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

module peFoundrySecondary 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && shouldDeploySecondaryFoundry && !empty(peSubnetResourceId) && !empty(dnsZoneFoundryServicesId) && !empty(dnsZoneFoundryOpenAiId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-aif-sec-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${foundrySecondaryName}'
        properties: {
          privateLinkServiceId: foundrySecondary!.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-services-ai-azure-com'
          privateDnsZoneResourceId: dnsZoneFoundryServicesId!
        }
        {
          name: 'privatelink-openai-azure-com'
          privateDnsZoneResourceId: dnsZoneFoundryOpenAiId!
        }
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

module peSpeech 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-spch-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${speechName}'
        properties: {
          privateLinkServiceId: speechAccount.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

module peLanguage 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-lang-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${languageName}'
        properties: {
          privateLinkServiceId: languageAccount.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

module peDocIntelligence 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCognitiveServicesId)) {
  params: {
    name: 'pe-di-${workloadName}-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${docIntelName}'
        properties: {
          privateLinkServiceId: docIntelligenceAccount.outputs.resourceId
          groupIds: [
            'account'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-cognitiveservices-azure-com'
          privateDnsZoneResourceId: dnsZoneCognitiveServicesId!
        }
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the primary Foundry AIServices account.')
output foundryPrimaryResourceId string = foundryPrimary.outputs.resourceId

@description('Resource name of the primary Foundry AIServices account.')
output foundryPrimaryName string = foundryPrimary.outputs.name

@description('Custom subdomain prefix of the primary Foundry account.')
output foundryPrimarySubdomain string = '${foundryPrimaryName}-${uniqueSuffix}'

@description('Foundry Services v2 endpoint URI for the primary account.')
output foundryPrimaryServicesEndpoint string = 'https://${foundryPrimaryName}-${uniqueSuffix}.services.ai.azure.com'

@description('OpenAI endpoint URI for the primary Foundry account (used by APIM embeddings backend).')
output foundryPrimaryOpenAiEndpoint string = 'https://${foundryPrimaryName}-${uniqueSuffix}.openai.azure.com'

@description('ARM resource ID of the Foundry Project v2 child resource.')
output foundryProjectResourceId string = foundryProject.id

@description('Name of the Foundry Project v2 child resource.')
output foundryProjectName string = foundryProject.name

@description('System-Assigned Managed Identity principal ID of the Foundry Project v2.')
output foundryProjectPrincipalId string = foundryProject.identity.principalId

@description('Project v2 API endpoint on the primary Foundry account.')
output foundryProjectEndpoint string = 'https://${foundryPrimaryName}-${uniqueSuffix}.services.ai.azure.com/api/projects/${foundryProjectName}'

@description('Optional ARM resource ID of the secondary Foundry failover account in westcentralus.')
output foundrySecondaryResourceId string? = shouldDeploySecondaryFoundry ? foundrySecondary!.outputs.resourceId : null

@description('Optional Foundry Services v2 endpoint URI for the secondary failover account.')
output foundrySecondaryServicesEndpoint string? = shouldDeploySecondaryFoundry
  ? 'https://${foundrySecondaryName}-${uniqueSuffix}.services.ai.azure.com'
  : null

@description('ARM resource ID of the Azure AI Content Safety account.')
output contentSafetyResourceId string = contentSafety.outputs.resourceId

@description('HTTPS endpoint of the Azure AI Content Safety account.')
output contentSafetyEndpoint string = contentSafety.outputs.endpoint

@description('ARM resource ID of the Azure Speech account (advisor).')
output speechResourceId string = speechAccount.outputs.resourceId

@description('HTTPS endpoint of the Azure Speech account.')
output speechEndpoint string = speechAccount.outputs.endpoint

@description('ARM resource ID of the Azure AI Language PII account (advisor).')
output languageResourceId string = languageAccount.outputs.resourceId

@description('HTTPS endpoint of the Azure AI Language PII account.')
output languageEndpoint string = languageAccount.outputs.endpoint

@description('ARM resource ID of the Azure Document Intelligence account (deep_research).')
output docIntelligenceResourceId string = docIntelligenceAccount.outputs.resourceId

@description('HTTPS endpoint of the Azure Document Intelligence account.')
output docIntelligenceEndpoint string = docIntelligenceAccount.outputs.endpoint

@description('Optional ARM resource ID of the gated Microsoft Web IQ account.')
output webIqResourceId string? = enableWebIq ? webIqAccount.id : null
