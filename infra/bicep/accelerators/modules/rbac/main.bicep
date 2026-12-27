metadata name = 'AI Accelerators Explicit Least-Privilege RBAC Module'
metadata description = 'Assigns explicit resource-scoped RBAC across App Insights, Foundry, Content Safety, Search, Domain AI, Storage, ACR, Web PubSub, and hostedAgentPrincipalIds (EC-35).'

import { WorkloadIdentityMap } from '../../types.bicep'

/* ============================================================================
   Parameters (Resource Names for existing Lookups per bicep.instructions.md)
   ============================================================================ */

@description('Resource name of the Azure Container Registry.')
param acrName string

@description('System-Assigned Managed Identity principal ID of APIM.')
param apimSystemPrincipalId string

@description('Resource name of Application Insights.')
param appInsightsName string

@description('Resource name of Azure AI Content Safety.')
param contentSafetyName string

@description('Resource name of Azure Document Intelligence.')
param docIntelligenceName string

@description('Resource name of the primary Foundry AIServices account.')
param foundryPrimaryName string

@description('System-Assigned Managed Identity principal ID of the Foundry Project v2.')
param foundryProjectPrincipalId string

@description('Optional resource name of the secondary Foundry failover account.')
param foundrySecondaryName string?

@description('Optional Entra Agent ID principal IDs for opt-in Foundry Hosted Agents (EC-35).')
param hostedAgentPrincipalIds string[]

@description('Structured map of all eight workload, gateway, evaluation, and PII vault managed identities.')
param identities WorkloadIdentityMap

@description('Resource name of Azure AI Language PII.')
param languageName string

@description('Resource name of Azure AI Search.')
param searchName string

@description('System-Assigned Managed Identity principal ID of Azure AI Search.')
param searchSystemPrincipalId string

@description('Whether the secondary Foundry failover account is deployed.')
param shouldDeploySecondaryFoundry bool

@description('Resource name of Azure Speech.')
param speechName string

@description('Resource name of the Storage Account.')
param storageName string

@description('Resource name of Azure Web PubSub.')
param webPubSubName string

/* ============================================================================
   Built-In Azure Role Definition IDs
   ============================================================================ */

var monitoringMetricsPublisherRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '3913510d-42f4-4e42-8a64-420c390055eb'
)
var cognitiveServicesUserRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'a97b65f3-24c7-4388-baec-2e87135dc908'
)
var cognitiveServicesOpenAiUserRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
)
var azureAiUserRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '53ca6127-db72-4b80-b1b0-d745d6d5456d'
)
var cognitiveServicesSpeechUserRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'f2dc8367-1007-4938-bd23-fe263f013447'
)
var searchIndexDataReaderRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '1407120a-92aa-4202-b7e9-c0e197c71c8f'
)
var searchIndexDataContributorRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
)
var searchServiceContributorRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
)
var storageBlobDataContributorRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
)
var storageBlobDataReaderRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
)
var acrPullRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '7f951dda-4ed3-4680-a7ca-43fe172d538d'
)
var webPubSubServiceOwnerRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '12cf5a90-567b-43ae-8102-96cf46c7d9b4'
)

/* ============================================================================
   Existing Target Resources
   ============================================================================ */

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

resource foundryPrimary 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryPrimaryName
}

resource foundrySecondary 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = if (shouldDeploySecondaryFoundry && !empty(foundrySecondaryName)) {
  name: foundrySecondaryName!
}

resource contentSafety 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: contentSafetyName
}

resource speechAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: speechName
}

resource languageAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: languageName
}

resource docIntelligence 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: docIntelligenceName
}

resource searchService 'Microsoft.Search/searchServices@2025-05-01' existing = {
  name: searchName
}

resource storageAccount 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: storageName
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: storageAccount
  name: 'default'
}

resource containerSessionUploads 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: 'session-uploads'
}

resource containerResearchUploads 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: 'research-uploads'
}

resource containerIqSecCorpus 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: 'iq-sec-corpus'
}

resource containerIqPlaybooks 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: 'iq-playbooks'
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: acrName
}

resource webPubSub 'Microsoft.SignalRService/webPubSub@2024-03-01' existing = {
  name: webPubSubName
}

/* ============================================================================
   1. Application Insights: Monitoring Metrics Publisher for Workload & Gateway UAMIs
      (M-04: uami-pii-vault excluded so it remains exclusively scoped to cosmos-pii-vault + pii-hmac-salt)
   ============================================================================ */

var metricsPublisherPrincipals string[] = union(
  [
    identities.finagent.principalId
    identities.finagentMcp.principalId
    identities.finagentM365.principalId
    identities.deepresearch.principalId
    identities.advisor.principalId
    identities.eval.principalId
    identities.apim.principalId
  ],
  hostedAgentPrincipalIds
)

resource appInsightsMetricsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in metricsPublisherPrincipals: {
    name: guid(appInsights.id, pid, monitoringMetricsPublisherRoleId)
    scope: appInsights
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: monitoringMetricsPublisherRoleId
      description: 'Required for Entra-authenticated OTLP ingestion when Application Insights disableLocalAuth=true.'
    }
  }
]

/* ============================================================================
   2. Azure AI Content Safety: Cognitive Services User (APIM + App UAMIs)
   ============================================================================ */

var contentSafetyPrincipals string[] = union(
  [
    identities.apim.principalId
    identities.finagent.principalId
    identities.finagentM365.principalId
    identities.deepresearch.principalId
    identities.advisor.principalId
    identities.eval.principalId
  ],
  hostedAgentPrincipalIds
)

resource contentSafetyUsers 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in contentSafetyPrincipals: {
    name: guid(contentSafety.id, pid, cognitiveServicesUserRoleId)
    scope: contentSafety
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: cognitiveServicesUserRoleId
      description: 'Authorizes APIM llm-content-safety and app Prompt Shield document screening.'
    }
  }
]

/* ============================================================================
   3. Primary & Secondary Foundry: OpenAI User & Azure AI User
   ============================================================================ */

var foundryOpenAiPrincipals string[] = union(
  [
    identities.apim.principalId
    apimSystemPrincipalId
    searchSystemPrincipalId
    identities.eval.principalId
  ],
  hostedAgentPrincipalIds
)

resource foundryPrimaryOpenAiUsers 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in foundryOpenAiPrincipals: {
    name: guid(foundryPrimary.id, pid, cognitiveServicesOpenAiUserRoleId)
    scope: foundryPrimary
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: cognitiveServicesOpenAiUserRoleId
      description: 'Grants OpenAI model/embedding invocation on parent Foundry account (incl. APIM System MI & Search MI).'
    }
  }
]

// H-14: Workload apps (finagent, deepresearch, advisor) have ZERO direct Foundry data-plane RBAC and MUST traverse APIM (S-02, S-13, FR-008).
var foundryAiUserPrincipals string[] = union(
  [
    identities.apim.principalId
    foundryProjectPrincipalId
    identities.eval.principalId
  ],
  hostedAgentPrincipalIds
)

resource foundryPrimaryAiUsers 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in foundryAiUserPrincipals: {
    name: guid(foundryPrimary.id, pid, azureAiUserRoleId)
    scope: foundryPrimary
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: azureAiUserRoleId
      description: 'Grants Foundry v2 Responses/Projects invocation and scheduled cloud evaluation access.'
    }
  }
]

resource foundrySecondaryOpenAiApim 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (shouldDeploySecondaryFoundry && !empty(foundrySecondaryName)) {
  name: guid(foundrySecondary.id, identities.apim.principalId, cognitiveServicesOpenAiUserRoleId)
  scope: foundrySecondary
  properties: {
    principalId: identities.apim.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: cognitiveServicesOpenAiUserRoleId
    description: 'Authorizes APIM gateway Priority-2 failover inference on secondary Foundry account.'
  }
}

resource foundrySecondaryAiApim 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (shouldDeploySecondaryFoundry && !empty(foundrySecondaryName)) {
  name: guid(foundrySecondary.id, identities.apim.principalId, azureAiUserRoleId)
  scope: foundrySecondary
  properties: {
    principalId: identities.apim.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: azureAiUserRoleId
    description: 'Authorizes APIM gateway https://ai.azure.com/ audience on secondary Foundry account.'
  }
}

/* ============================================================================
   4. Foundry IQ Search: Index Data Reader for Workloads & Contributor for Project
   ============================================================================ */

var searchReaderPrincipals string[] = union(
  [
    identities.finagent.principalId
    identities.deepresearch.principalId
    identities.advisor.principalId
    identities.eval.principalId
  ],
  hostedAgentPrincipalIds
)

resource searchIndexReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in searchReaderPrincipals: {
    name: guid(searchService.id, pid, searchIndexDataReaderRoleId)
    scope: searchService
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: searchIndexDataReaderRoleId
    }
  }
]

resource searchProjectIndexContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(searchService.id, foundryProjectPrincipalId, searchIndexDataContributorRoleId)
  scope: searchService
  properties: {
    principalId: foundryProjectPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: searchIndexDataContributorRoleId
  }
}

resource searchProjectServiceContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(searchService.id, foundryProjectPrincipalId, searchServiceContributorRoleId)
  scope: searchService
  properties: {
    principalId: foundryProjectPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: searchServiceContributorRoleId
  }
}

/* ============================================================================
   5. Domain AI Accounts: Speech, Language PII & Document Intelligence
   ============================================================================ */

resource advisorSpeechUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(speechAccount.id, identities.advisor.principalId, cognitiveServicesSpeechUserRoleId)
  scope: speechAccount
  properties: {
    principalId: identities.advisor.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: cognitiveServicesSpeechUserRoleId
  }
}

// M-04: Only uami-advisor calls Azure AI Language PII; uami-pii-vault is exclusively scoped to cosmos-pii-vault + pii-hmac-salt secret.
resource advisorLanguagePiiUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(languageAccount.id, identities.advisor.principalId, cognitiveServicesUserRoleId)
  scope: languageAccount
  properties: {
    principalId: identities.advisor.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: cognitiveServicesUserRoleId
    description: 'Authorizes advisor_productivity_app (uami-advisor) to invoke Azure AI Language PII detection.'
  }
}

resource deepresearchDocIntelUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(docIntelligence.id, identities.deepresearch.principalId, cognitiveServicesUserRoleId)
  scope: docIntelligence
  properties: {
    principalId: identities.deepresearch.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: cognitiveServicesUserRoleId
  }
}

/* ============================================================================
   6. Child-Container-Scoped Storage RBAC (M-05), ACR & Web PubSub
   ============================================================================ */

var sessionUploadsContributors string[] = [
  identities.finagent.principalId
  identities.deepresearch.principalId
]

resource sessionUploadsBlobContributors 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in sessionUploadsContributors: {
    name: guid(containerSessionUploads.id, pid, storageBlobDataContributorRoleId)
    scope: containerSessionUploads
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: storageBlobDataContributorRoleId
      description: 'Container-scoped Blob Data Contributor on session-uploads (1-day lifecycle purge; M-05).'
    }
  }
]

var researchUploadsContributors string[] = [
  identities.deepresearch.principalId
  foundryProjectPrincipalId
]

resource researchUploadsBlobContributors 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in researchUploadsContributors: {
    name: guid(containerResearchUploads.id, pid, storageBlobDataContributorRoleId)
    scope: containerResearchUploads
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: storageBlobDataContributorRoleId
      description: 'Container-scoped Blob Data Contributor on research-uploads (never iq-sec-corpus; M-05).'
    }
  }
]

var secCorpusReaders string[] = union(
  [
    searchSystemPrincipalId
    identities.finagent.principalId
    identities.deepresearch.principalId
  ],
  hostedAgentPrincipalIds
)

resource secCorpusBlobReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in secCorpusReaders: {
    name: guid(containerIqSecCorpus.id, pid, storageBlobDataReaderRoleId)
    scope: containerIqSecCorpus
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: storageBlobDataReaderRoleId
      description: 'Container-scoped read-only access to iq-sec-corpus (zero workload write access; M-05).'
    }
  }
]

var playbooksReaders string[] = union(
  [
    searchSystemPrincipalId
    identities.deepresearch.principalId
    foundryProjectPrincipalId
  ],
  hostedAgentPrincipalIds
)

resource playbooksBlobReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for pid in playbooksReaders: {
    name: guid(containerIqPlaybooks.id, pid, storageBlobDataReaderRoleId)
    scope: containerIqPlaybooks
    properties: {
      principalId: pid
      principalType: 'ServicePrincipal'
      roleDefinitionId: storageBlobDataReaderRoleId
      description: 'Container-scoped read-only access to iq-playbooks (M-05).'
    }
  }
]

// M-06: Workload Container App UAMIs receive AcrPull directly on containerRegistry prior to Container App creation;
// Foundry Project MI receives AcrPull here for opt-in Hosted Agent image pulls.
resource foundryProjectAcrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, foundryProjectPrincipalId, acrPullRoleId)
  scope: acr
  properties: {
    principalId: foundryProjectPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrPullRoleId
  }
}

resource finagentWebPubSubOwner 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(webPubSub.id, identities.finagent.principalId, webPubSubServiceOwnerRoleId)
  scope: webPubSub
  properties: {
    principalId: identities.finagent.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: webPubSubServiceOwnerRoleId
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('Count of workload and hosted-agent principals granted Monitoring Metrics Publisher on App Insights.')
output metricsPublisherPrincipalCount int = length(metricsPublisherPrincipals)
