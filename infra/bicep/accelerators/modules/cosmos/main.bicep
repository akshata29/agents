metadata name = 'AI Accelerators Dual Cosmos DB Isolation Module'
metadata description = 'Provisions cosmos-accel-state-* (7 state/audit containers) and isolated cosmos-pii-vault-* (24h TTL, exclusive to uami-pii-vault per COND-PRIV-03).'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Principal IDs of workload/host UAMIs authorized for accelerator_state DB (never cosmos-pii-vault).')
param appStatePrincipalIds string[]

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.documents.azure.com Private DNS zone.')
param dnsZoneCosmosId string?

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Optional Entra Agent ID principal IDs for opt-in Foundry Hosted Agents authorized on accelerator_state DB.')
param hostedAgentPrincipalIds string[]

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Principal ID of isolated uami-pii-vault granted exclusive SQL Data Contributor on cosmos-pii-vault.')
param piiVaultPrincipalId string

@description('Primary Azure region (eastus2).')
param primaryLocation AllowedAzureLocation

@description('Short region token used in resource names (for example eus2).')
param primaryRegionShort string

@description('Secondary policy-permitted failover region (westcentralus).')
param secondaryLocation AllowedAzureLocation

@description('Mandatory governance tags applied to both Cosmos DB accounts.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 5)
var stateAccountName string = 'cosmos-${workloadName}-state-${environmentName}-${uniqueSuffix}'
var piiAccountName string = 'cosmos-pii-vault-${environmentName}-${uniqueSuffix}'
var stateMaxRu int = environmentName == 'prod' ? 4000 : 1000
var isZoneRedundant bool = environmentName == 'prod'
var allStatePrincipalIds string[] = union(appStatePrincipalIds, hostedAgentPrincipalIds)

var stateLocations = environmentName == 'dev'
  ? [
      {
        locationName: primaryLocation
        failoverPriority: 0
        isZoneRedundant: false
      }
    ]
  : [
      {
        locationName: primaryLocation
        failoverPriority: 0
        isZoneRedundant: isZoneRedundant
      }
      {
        locationName: secondaryLocation
        failoverPriority: 1
        isZoneRedundant: isZoneRedundant
      }
    ]

var piiLocations = environmentName == 'prod'
  ? [
      {
        locationName: primaryLocation
        failoverPriority: 0
        isZoneRedundant: true
      }
      {
        locationName: secondaryLocation
        failoverPriority: 1
        isZoneRedundant: true
      }
    ]
  : [
      {
        locationName: primaryLocation
        failoverPriority: 0
        isZoneRedundant: false
      }
    ]

/* ============================================================================
   1. Application State Account: cosmos-accel-state-* (accelerator_state DB)
   ============================================================================ */

resource cosmosStateAccount 'Microsoft.DocumentDB/databaseAccounts@2025-04-15' = {
  name: stateAccountName
  location: primaryLocation
  kind: 'GlobalDocumentDB'
  tags: tags
  properties: {
    databaseAccountOfferType: 'Standard'
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    publicNetworkAccess: deployPrivateNetworking ? 'Disabled' : 'Enabled'
    enableAutomaticFailover: environmentName != 'dev'
    consistencyPolicy: {
      defaultConsistencyLevel: 'Session'
    }
    locations: stateLocations
    backupPolicy: {
      type: 'Continuous'
      continuousModeProperties: {
        tier: 'Continuous7Days'
      }
    }
  }
}

resource stateDatabase 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2025-04-15' = {
  parent: cosmosStateAccount
  name: 'accelerator_state'
  tags: tags
  properties: {
    resource: {
      id: 'accelerator_state'
    }
    options: {
      autoscaleSettings: {
        maxThroughput: stateMaxRu
      }
    }
  }
}

var stateContainers = [
  {
    name: 'finagent_sessions'
    partitionKeyPath: '/session_id'
    defaultTtl: 7776000
  }
  {
    name: 'deep_research_sessions'
    partitionKeyPath: '/session_id'
    defaultTtl: 7776000
  }
  {
    name: 'advisor_sessions'
    partitionKeyPath: '/session_id'
    defaultTtl: 7776000
  }
  {
    name: 'm365_state'
    partitionKeyPath: '/id'
    defaultTtl: 2592000
  }
  {
    name: 'maf_checkpoints'
    partitionKeyPath: '/workflow_run_id'
    defaultTtl: 2592000
  }
  {
    name: 'iq_retrieval_audit'
    partitionKeyPath: '/session_id'
    defaultTtl: 7776000
  }
]

resource ttlContainers 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2025-04-15' = [
  for c in stateContainers: {
    parent: stateDatabase
    name: c.name
    tags: tags
    properties: {
      resource: {
        id: c.name
        partitionKey: {
          paths: [
            c.partitionKeyPath
          ]
          kind: 'Hash'
          version: 2
        }
        defaultTtl: c.defaultTtl
      }
    }
  }
]

// Immutable compliance audit container: NO defaultTtl / TTL disabled until customer D14 schedule (COND-PRIV-04).
resource hitlApprovalAuditContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2025-04-15' = {
  parent: stateDatabase
  name: 'hitl_approval_audit'
  tags: tags
  properties: {
    resource: {
      id: 'hitl_approval_audit'
      partitionKey: {
        paths: [
          '/workflow_run_id'
        ]
        kind: 'Hash'
        version: 2
      }
    }
  }
}

// Database-scoped SQL Data Contributor (00000000-0000-0000-0000-000000000002) — never account-root!
resource stateSqlRoleAssignments 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2025-04-15' = [
  for principalId in allStatePrincipalIds: {
    parent: cosmosStateAccount
    name: guid(cosmosStateAccount.id, stateDatabase.name, principalId, '00000000-0000-0000-0000-000000000002')
    properties: {
      roleDefinitionId: '${cosmosStateAccount.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002'
      principalId: principalId
      scope: '${cosmosStateAccount.id}/dbs/${stateDatabase.name}'
    }
  }
]

/* ============================================================================
   2. Isolated PII Token Vault Account: cosmos-pii-vault-* (COND-PRIV-03)
   ============================================================================ */

resource cosmosPiiAccount 'Microsoft.DocumentDB/databaseAccounts@2025-04-15' = {
  name: piiAccountName
  location: primaryLocation
  kind: 'GlobalDocumentDB'
  tags: tags
  properties: {
    databaseAccountOfferType: 'Standard'
    disableLocalAuth: true
    disableKeyBasedMetadataWriteAccess: true
    publicNetworkAccess: deployPrivateNetworking ? 'Disabled' : 'Enabled'
    isVirtualNetworkFilterEnabled: deployPrivateNetworking
    networkAclBypass: 'None'
    ipRules: []
    enableAutomaticFailover: environmentName == 'prod'
    consistencyPolicy: {
      defaultConsistencyLevel: 'Strong'
    }
    locations: piiLocations
    backupPolicy: {
      type: 'Continuous'
      continuousModeProperties: {
        tier: 'Continuous7Days'
      }
    }
  }
}

resource piiDatabase 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2025-04-15' = {
  parent: cosmosPiiAccount
  name: 'pii_token_vault'
  tags: tags
  properties: {
    resource: {
      id: 'pii_token_vault'
    }
    options: {
      autoscaleSettings: {
        maxThroughput: 1000
      }
    }
  }
}

resource piiTokensContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2025-04-15' = {
  parent: piiDatabase
  name: 'pii_tokens'
  tags: tags
  properties: {
    resource: {
      id: 'pii_tokens'
      partitionKey: {
        paths: [
          '/session_id'
        ]
        kind: 'Hash'
        version: 2
      }
      defaultTtl: 86400
    }
  }
}

// EXCLUSIVE SQL Data Contributor assignment for uami-pii-vault ONLY (403 to all app/host/eval UAMIs!).
resource piiSqlRoleAssignment 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2025-04-15' = {
  parent: cosmosPiiAccount
  name: guid(cosmosPiiAccount.id, piiDatabase.name, piiVaultPrincipalId, '00000000-0000-0000-0000-000000000002')
  properties: {
    roleDefinitionId: '${cosmosPiiAccount.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002'
    principalId: piiVaultPrincipalId
    scope: '${cosmosPiiAccount.id}/dbs/${piiDatabase.name}'
  }
}

/* ============================================================================
   Optional Private Endpoints (AVM 0.12.2)
   ============================================================================ */

module peCosmosState 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCosmosId)) {
  params: {
    name: 'pe-cosmos-state-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${cosmosStateAccount.name}'
        properties: {
          privateLinkServiceId: cosmosStateAccount.id
          groupIds: [
            'Sql'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-documents-azure-com'
          privateDnsZoneResourceId: dnsZoneCosmosId!
        }
      ]
    }
  }
}

module peCosmosPii 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneCosmosId)) {
  params: {
    name: 'pe-cosmos-pii-${environmentName}-${primaryRegionShort}'
    location: primaryLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${cosmosPiiAccount.name}'
        properties: {
          privateLinkServiceId: cosmosPiiAccount.id
          groupIds: [
            'Sql'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-documents-azure-com'
          privateDnsZoneResourceId: dnsZoneCosmosId!
        }
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of cosmos-accel-state-* account.')
output stateAccountResourceId string = cosmosStateAccount.id

@description('Account name of cosmos-accel-state-*.')
output stateAccountName string = cosmosStateAccount.name

@description('HTTPS document endpoint of cosmos-accel-state-*.')
output stateAccountEndpoint string = cosmosStateAccount.properties.documentEndpoint

@description('Database name for application state, checkpoints, and immutable HITL audit.')
output stateDatabaseName string = stateDatabase.name

@description('ARM resource ID of isolated cosmos-pii-vault-* account.')
output piiVaultAccountResourceId string = cosmosPiiAccount.id

@description('Account name of isolated cosmos-pii-vault-*.')
output piiVaultAccountName string = cosmosPiiAccount.name

@description('HTTPS document endpoint of isolated cosmos-pii-vault-*.')
output piiVaultAccountEndpoint string = cosmosPiiAccount.properties.documentEndpoint
