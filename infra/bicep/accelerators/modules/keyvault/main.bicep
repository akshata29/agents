metadata name = 'AI Accelerators RBAC Key Vault & Child-Secret RBAC Module'
metadata description = 'Provisions RBAC-only Key Vault with purge protection, metadata-only secret placeholders, and per-secret Key Vault Secrets User RBAC (COND-SEC).'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Principal ID of uami-deepresearch granted secret-scoped access solely to tavily-api-key.')
param deepresearchPrincipalId string

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.vaultcore.azure.net Private DNS zone.')
param dnsZoneKeyVaultId string?

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Principal ID of uami-finagent granted secret-scoped access solely to fmp-api-key.')
param finagentPrincipalId string

@description('Primary Azure region for the Key Vault.')
param location AllowedAzureLocation

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Principal ID of isolated uami-pii-vault granted secret-scoped access solely to pii-hmac-salt.')
param piiVaultPrincipalId string

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('Mandatory governance tags applied to the Key Vault and child resources.')
param tags MandatoryResourceTags

@description('Microsoft Entra tenant ID owning Key Vault RBAC.')
param tenantId string

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 5)
var keyVaultName string = take('kv-${workloadName}-${environmentName}-${uniqueSuffix}', 24)
var keyVaultSecretsUserRoleId string = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '4633458b-17de-408a-b874-0445c86b69e6'
)

/* ============================================================================
   Key Vault (RBAC Mode Only, Purge Protection Enabled)
   ============================================================================ */

resource keyVault 'Microsoft.KeyVault/vaults@2024-11-01' = {
  name: keyVaultName
  location: location
  tags: tags
  properties: {
    tenantId: tenantId
    sku: {
      family: 'A'
      name: environmentName == 'prod' ? 'premium' : 'standard'
    }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: true
    publicNetworkAccess: deployPrivateNetworking ? 'Disabled' : 'Enabled'
    networkAcls: {
      bypass: 'AzureServices'
      defaultAction: deployPrivateNetworking ? 'Deny' : 'Allow'
    }
  }
}

/* ============================================================================
   Idempotent Disabled Placeholder Secrets (Zero Real Secrets in IaC!)
   ============================================================================ */

@onlyIfNotExists()
resource secretFmpApiKey 'Microsoft.KeyVault/vaults/secrets@2024-11-01' = {
  parent: keyVault
  name: 'fmp-api-key'
  tags: tags
  properties: {
    contentType: 'text/plain; placeholder=populate-out-of-band'
    value: '<placeholder-disabled-set-out-of-band>'
    attributes: {
      enabled: false
    }
  }
}

@onlyIfNotExists()
resource secretTavilyApiKey 'Microsoft.KeyVault/vaults/secrets@2024-11-01' = {
  parent: keyVault
  name: 'tavily-api-key'
  tags: tags
  properties: {
    contentType: 'text/plain; placeholder=populate-out-of-band'
    value: '<placeholder-disabled-set-out-of-band>'
    attributes: {
      enabled: false
    }
  }
}

@onlyIfNotExists()
resource secretPiiHmacSalt 'Microsoft.KeyVault/vaults/secrets@2024-11-01' = {
  parent: keyVault
  name: 'pii-hmac-salt'
  tags: tags
  properties: {
    contentType: 'text/plain; placeholder=populate-out-of-band'
    value: '<placeholder-disabled-set-out-of-band>'
    attributes: {
      enabled: false
    }
  }
}

/* ============================================================================
   Per-Secret Least-Privilege RBAC (Never Vault-Wide Scope!)
   ============================================================================ */

resource fmpSecretRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(secretFmpApiKey.id, finagentPrincipalId, keyVaultSecretsUserRoleId)
  scope: secretFmpApiKey
  properties: {
    principalId: finagentPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: keyVaultSecretsUserRoleId
    description: 'Grants uami-finagent read access exclusively to child secret fmp-api-key.'
  }
}

resource tavilySecretRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(secretTavilyApiKey.id, deepresearchPrincipalId, keyVaultSecretsUserRoleId)
  scope: secretTavilyApiKey
  properties: {
    principalId: deepresearchPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: keyVaultSecretsUserRoleId
    description: 'Grants uami-deepresearch read access exclusively to child secret tavily-api-key.'
  }
}

resource piiHmacSecretRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(secretPiiHmacSalt.id, piiVaultPrincipalId, keyVaultSecretsUserRoleId)
  scope: secretPiiHmacSalt
  properties: {
    principalId: piiVaultPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: keyVaultSecretsUserRoleId
    description: 'Grants isolated uami-pii-vault read access exclusively to child secret pii-hmac-salt.'
  }
}

/* ============================================================================
   Optional Private Endpoint (AVM 0.12.2)
   ============================================================================ */

module keyVaultPrivateEndpoint 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneKeyVaultId)) {
  params: {
    name: 'pe-kv-${workloadName}-${environmentName}-${regionShort}'
    location: location
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${keyVault.name}'
        properties: {
          privateLinkServiceId: keyVault.id
          groupIds: [
            'vault'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-vaultcore-azure-net'
          privateDnsZoneResourceId: dnsZoneKeyVaultId!
        }
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the RBAC Key Vault.')
output keyVaultResourceId string = keyVault.id

@description('Name of the RBAC Key Vault.')
output keyVaultName string = keyVault.name

@description('Base vault URI of the RBAC Key Vault.')
output keyVaultUri string = keyVault.properties.vaultUri

@description('Versionless secret URI for fmp-api-key (consumed via Container Apps secretRef).')
output fmpSecretUri string = '${keyVault.properties.vaultUri}secrets/${secretFmpApiKey.name}'

@description('Versionless secret URI for tavily-api-key (consumed via Container Apps secretRef).')
output tavilySecretUri string = '${keyVault.properties.vaultUri}secrets/${secretTavilyApiKey.name}'

@description('Versionless secret URI for pii-hmac-salt (consumed exclusively by uami-pii-vault).')
output piiHmacSaltSecretUri string = '${keyVault.properties.vaultUri}secrets/${secretPiiHmacSalt.name}'
