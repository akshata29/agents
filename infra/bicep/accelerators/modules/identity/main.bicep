metadata name = 'AI Accelerators Workload & Vault Managed Identities'
metadata description = 'Provisions eight dedicated User-Assigned Managed Identities (7 workload/gateway UAMIs + isolated uami-pii-vault) via AVM.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags, WorkloadIdentityMap } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Primary Azure region for managed identities.')
param location AllowedAzureLocation

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('Mandatory governance tags applied to every identity resource.')
param tags MandatoryResourceTags

/* ============================================================================
   Variables
   ============================================================================ */

var suffix string = '${environmentName}-${regionShort}'

/* ============================================================================
   AVM Modules (br/public:avm/res/managed-identity/user-assigned-identity:0.6.0)
   ============================================================================ */

module uamiFinagent 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-finagent-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiFinagentMcp 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-finagent-mcp-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiFinagentM365 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-finagent-m365-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiDeepresearch 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-deepresearch-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiAdvisor 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-advisor-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiEval 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-eval-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiApim 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-apim-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module uamiPiiVault 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  params: {
    name: 'uami-pii-vault-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('Structured map of all eight workload, gateway, evaluation, and isolated PII vault managed identities.')
output identities WorkloadIdentityMap = {
  finagent: {
    id: uamiFinagent.outputs.resourceId
    principalId: uamiFinagent.outputs.principalId
    clientId: uamiFinagent.outputs.clientId
    name: uamiFinagent.outputs.name
  }
  finagentMcp: {
    id: uamiFinagentMcp.outputs.resourceId
    principalId: uamiFinagentMcp.outputs.principalId
    clientId: uamiFinagentMcp.outputs.clientId
    name: uamiFinagentMcp.outputs.name
  }
  finagentM365: {
    id: uamiFinagentM365.outputs.resourceId
    principalId: uamiFinagentM365.outputs.principalId
    clientId: uamiFinagentM365.outputs.clientId
    name: uamiFinagentM365.outputs.name
  }
  deepresearch: {
    id: uamiDeepresearch.outputs.resourceId
    principalId: uamiDeepresearch.outputs.principalId
    clientId: uamiDeepresearch.outputs.clientId
    name: uamiDeepresearch.outputs.name
  }
  advisor: {
    id: uamiAdvisor.outputs.resourceId
    principalId: uamiAdvisor.outputs.principalId
    clientId: uamiAdvisor.outputs.clientId
    name: uamiAdvisor.outputs.name
  }
  eval: {
    id: uamiEval.outputs.resourceId
    principalId: uamiEval.outputs.principalId
    clientId: uamiEval.outputs.clientId
    name: uamiEval.outputs.name
  }
  apim: {
    id: uamiApim.outputs.resourceId
    principalId: uamiApim.outputs.principalId
    clientId: uamiApim.outputs.clientId
    name: uamiApim.outputs.name
  }
  piiVault: {
    id: uamiPiiVault.outputs.resourceId
    principalId: uamiPiiVault.outputs.principalId
    clientId: uamiPiiVault.outputs.clientId
    name: uamiPiiVault.outputs.name
  }
}
