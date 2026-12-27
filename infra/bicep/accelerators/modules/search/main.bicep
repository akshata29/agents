metadata name = 'AI Accelerators Foundry IQ Search Service Module'
metadata description = 'Provisions Azure AI Search (basic in dev, standard S1 2-replica in stg/prod; never S3HD in eastus2) with RBAC-only data-plane auth via AVM.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Whether private endpoint networking is enabled.')
param deployPrivateNetworking bool

@description('Optional ARM resource ID of privatelink.search.windows.net Private DNS zone.')
param dnsZoneSearchId string?

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Azure region for the Azure AI Search service (for example westcentralus when eastus2 capacity is exhausted).')
param location AllowedAzureLocation

@description('Optional ARM resource ID of snet-pe for Private Endpoint placement.')
param peSubnetResourceId string?

@description('Azure region for the Search Private Endpoint; must match the snet-pe VNet region (for example eastus2) while privateLinkServiceId targets searchService cross-region.')
param privateEndpointLocation AllowedAzureLocation = location

@description('Short region token used in the Search service resource name (for example wcus or eus2).')
param regionShort string

@description('Mandatory governance tags applied to the Search service.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var regionShortMap = {
  eastus2: 'eus2'
  westcentralus: 'wcus'
}
var privateEndpointRegionShort string = regionShortMap[privateEndpointLocation]
var uniqueSuffix string = take(uniqueString(resourceGroup().id, workloadName, environmentName), 5)
var searchName string = 'srch-${workloadName}-${environmentName}-${regionShort}-${uniqueSuffix}'

// Caldova eastus2 constraint: basic in dev, standard (S1, 2 replicas) in stg/prod — NEVER standard3/highDensity!
var searchSku 'basic' | 'standard' = environmentName == 'dev' ? 'basic' : 'standard'
var searchReplicas int = environmentName == 'dev' ? 1 : 2

/* ============================================================================
   AVM Search Service (br/public:avm/res/search/search-service:0.13.1)
   ============================================================================ */

module searchService 'br/public:avm/res/search/search-service:0.13.1' = {
  params: {
    name: searchName
    location: location
    sku: searchSku
    hostingMode: 'Default'
    computeType: 'Default'
    partitionCount: 1
    replicaCount: searchReplicas
    semanticSearch: 'standard'
    disableLocalAuth: true
    publicNetworkAccess: deployPrivateNetworking ? 'Disabled' : 'Enabled'
    managedIdentities: {
      systemAssigned: true
    }
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   Optional Private Endpoint (AVM 0.12.2)
   ============================================================================ */

module peSearch 'br/public:avm/res/network/private-endpoint:0.12.2' = if (deployPrivateNetworking && !empty(peSubnetResourceId) && !empty(dnsZoneSearchId)) {
  params: {
    name: 'pe-srch-${workloadName}-${environmentName}-${privateEndpointRegionShort}'
    location: privateEndpointLocation
    subnetResourceId: peSubnetResourceId!
    tags: tags
    enableTelemetry: false
    privateLinkServiceConnections: [
      {
        name: 'plsc-${searchName}'
        properties: {
          privateLinkServiceId: searchService.outputs.resourceId
          groupIds: [
            'searchService'
          ]
        }
      }
    ]
    privateDnsZoneGroup: {
      privateDnsZoneGroupConfigs: [
        {
          name: 'privatelink-search-windows-net'
          privateDnsZoneResourceId: dnsZoneSearchId!
        }
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the Foundry IQ Azure AI Search service.')
output searchResourceId string = searchService.outputs.resourceId

@description('Resource name of the Azure AI Search service.')
output searchName string = searchService.outputs.name

@description('HTTPS endpoint of the Azure AI Search service.')
output searchEndpoint string = searchService.outputs.endpoint

@description('System-Assigned Managed Identity principal ID of the Search service (for Foundry OpenAI User RBAC).')
output searchSystemPrincipalId string = searchService.outputs.?systemAssignedMIPrincipalId ?? ''
