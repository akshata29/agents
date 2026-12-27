metadata name = 'AI Accelerators Shared Bicep Types'
metadata description = 'Shared type definitions for Caldova Azure Policy compliance, UAMIs, and Foundry model deployments.'

/* ============================================================================
   Core Governance & Tagging Types (Caldova sredemo-foundation Deny Policies)
   ============================================================================ */

@export()
@description('Supported deployment environment tiers.')
type EnvironmentTier = 'dev' | 'stg' | 'prod'

@export()
@description('Policy-allowed Azure regions in Caldova subscription <environment-id>.')
type AllowedAzureLocation = 'eastus2' | 'westcentralus'

@export()
@sealed()
@description('Mandatory resource tags enforced by Caldova sredemo-foundation Deny policies on every RG and child resource.')
type MandatoryResourceTags = {
  @description('Mandatory resource owner alias tag.')
  owner: string

  @description('Mandatory environment tier tag.')
  tier: EnvironmentTier

  @description('Mandatory service identifier tag.')
  service: string
}

/* ============================================================================
   Managed Identity Output Contracts
   ============================================================================ */

@export()
@sealed()
@description('Metadata for a single User-Assigned Managed Identity.')
type ManagedIdentityInfo = {
  @description('ARM resource ID of the User-Assigned Managed Identity.')
  id: string

  @description('Entra service principal object ID of the User-Assigned Managed Identity.')
  principalId: string

  @description('Entra application/client ID of the User-Assigned Managed Identity.')
  clientId: string

  @description('Resource name of the User-Assigned Managed Identity.')
  name: string
}

@export()
@sealed()
@description('All eight dedicated User-Assigned Managed Identities for workload and PII vault isolation.')
type WorkloadIdentityMap = {
  @description('Dedicated identity for finagent_dynamic_app backend.')
  finagent: ManagedIdentityInfo

  @description('Dedicated identity for finagent Yahoo Finance Streamable HTTP MCP server.')
  finagentMcp: ManagedIdentityInfo

  @description('Dedicated identity for finagent M365 Agents SDK host.')
  finagentM365: ManagedIdentityInfo

  @description('Dedicated identity for deep_research_app backend.')
  deepresearch: ManagedIdentityInfo

  @description('Dedicated identity for advisor_productivity_app backend.')
  advisor: ManagedIdentityInfo

  @description('Dedicated identity for offline/canary evaluation harness.')
  eval: ManagedIdentityInfo

  @description('Dedicated identity for Azure API Management AI Gateway outbound auth.')
  apim: ManagedIdentityInfo

  @description('Isolated 8th identity exclusively authorized for cosmos-pii-vault and pii-hmac-salt secret.')
  piiVault: ManagedIdentityInfo
}

/* ============================================================================
   Foundry Model Deployment Types
   ============================================================================ */

@export()
@sealed()
@description('Specification for a Microsoft Foundry Cognitive Services model deployment.')
type FoundryModelDeployment = {
  @description('ARM deployment resource name.')
  name: string

  @description('Model catalog name (for example gpt-5.4, gpt-5.6-sol, gpt-5.4-mini, model-router, text-embedding-3-large).')
  modelName: string

  @description('Pinned GA model version.')
  modelVersion: string

  @description('Model provider format (OpenAI for GPT-5.x, embeddings, and model-router).')
  modelFormat: string

  @description('Deployment SKU name (GlobalStandard for Caldova 0-PTU baseline).')
  skuName: 'GlobalStandard' | 'DataZoneStandard' | 'Standard'

  @description('Provisioned TPM capacity units.')
  capacity: int
}
