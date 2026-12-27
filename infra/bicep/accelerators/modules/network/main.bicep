metadata name = 'AI Accelerators Spoke Network & Private DNS Module'
metadata description = 'Conditionally provisions the 10.20.0.0/16 AI Spoke VNet (never 192.168.0.0/24), 5 NSGs, and Private Link DNS zones via AVM.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('APIM SKU tier determining subnet delegation on snet-apim.')
param apimSkuName 'StandardV2' | 'PremiumV2'

@description('Whether to deploy the private spoke VNet, NSGs, and Private DNS zones.')
param deployPrivateNetworking bool

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Primary Azure region for regional network resources.')
param location AllowedAzureLocation

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('Mandatory governance tags applied to every network resource.')
param tags MandatoryResourceTags

@description('Address space for the spoke VNet (strictly 10.20.0.0/16; 192.168.0.0/24 is forbidden per L3-W49).')
@allowed([
  '10.20.0.0/16'
])
param vnetAddressPrefix string

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var suffix string = '${workloadName}-${environmentName}-${regionShort}'
var vnetName string = 'vnet-${suffix}'
var apimDelegation string = apimSkuName == 'PremiumV2' ? 'Microsoft.ApiManagement/service' : 'Microsoft.Web/serverFarms'

/* ============================================================================
   Network Security Groups (AVM 0.5.4)
   ============================================================================ */

module nsgAca 'br/public:avm/res/network/network-security-group:0.5.4' = if (deployPrivateNetworking) {
  params: {
    name: 'nsg-aca-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module nsgApim 'br/public:avm/res/network/network-security-group:0.5.4' = if (deployPrivateNetworking) {
  params: {
    name: 'nsg-apim-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module nsgFoundryAgents 'br/public:avm/res/network/network-security-group:0.5.4' = if (deployPrivateNetworking) {
  params: {
    name: 'nsg-foundry-agents-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
    securityRules: [
      {
        name: 'Allow-EntraId-Https-Outbound'
        properties: {
          access: 'Allow'
          direction: 'Outbound'
          priority: 100
          protocol: 'Tcp'
          sourceAddressPrefix: '10.20.3.0/24'
          sourcePortRange: '*'
          destinationAddressPrefix: 'AzureActiveDirectory'
          destinationPortRange: '443'
          description: 'Allow Foundry Hosted Agent sandbox outbound HTTPS to Microsoft Entra ID.'
        }
      }
      {
        name: 'Allow-VNet-Internal-Outbound'
        properties: {
          access: 'Allow'
          direction: 'Outbound'
          priority: 110
          protocol: 'Tcp'
          sourceAddressPrefix: '10.20.3.0/24'
          sourcePortRange: '*'
          destinationAddressPrefix: 'VirtualNetwork'
          destinationPortRange: '443'
          description: 'Allow Foundry Hosted Agent sandbox outbound HTTPS to Private Endpoints and APIM.'
        }
      }
    ]
  }
}

module nsgPe 'br/public:avm/res/network/network-security-group:0.5.4' = if (deployPrivateNetworking) {
  params: {
    name: 'nsg-pe-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

module nsgRunners 'br/public:avm/res/network/network-security-group:0.5.4' = if (deployPrivateNetworking) {
  params: {
    name: 'nsg-runners-${suffix}'
    location: location
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   Spoke Virtual Network (10.20.0.0/16 — Never 192.168.0.0/24)
   ============================================================================ */

module vnet 'br/public:avm/res/network/virtual-network:0.10.2' = if (deployPrivateNetworking) {
  params: {
    name: vnetName
    location: location
    addressPrefixes: [
      vnetAddressPrefix
    ]
    tags: tags
    enableTelemetry: false
    subnets: [
      {
        name: 'snet-aca'
        addressPrefix: '10.20.0.0/23'
        delegation: 'Microsoft.App/environments'
        networkSecurityGroupResourceId: nsgAca!.outputs.resourceId
      }
      {
        name: 'snet-apim'
        addressPrefix: '10.20.2.0/26'
        delegation: apimDelegation
        networkSecurityGroupResourceId: nsgApim!.outputs.resourceId
      }
      {
        name: 'snet-foundry-agents'
        addressPrefix: '10.20.3.0/24'
        delegation: 'Microsoft.App/environments'
        networkSecurityGroupResourceId: nsgFoundryAgents!.outputs.resourceId
      }
      {
        name: 'snet-pe'
        addressPrefix: '10.20.4.0/24'
        privateEndpointNetworkPolicies: 'Disabled'
        networkSecurityGroupResourceId: nsgPe!.outputs.resourceId
      }
      {
        name: 'snet-cicd-runners'
        addressPrefix: '10.20.5.0/27'
        networkSecurityGroupResourceId: nsgRunners!.outputs.resourceId
      }
    ]
  }
}

/* ============================================================================
   Private DNS Zones (Global Scope, Linked to Spoke VNet)
   ============================================================================ */

var privateDnsZoneNames string[] = [
  'privatelink.services.ai.azure.com'
  'privatelink.openai.azure.com'
  'privatelink.cognitiveservices.azure.com'
  'privatelink.search.windows.net'
  'privatelink.documents.azure.com'
  'privatelink.redisenterprise.cache.azure.net'
  'privatelink.blob.${environment().suffixes.storage}'
  'privatelink.azurecr.io'
  'privatelink.webpubsub.azure.com'
  'privatelink.vaultcore.azure.net'
  'privatelink.${location}.azurecontainerapps.io'
]

module privateDnsZones 'br/public:avm/res/network/private-dns-zone:0.8.1' = [
  for zoneName in privateDnsZoneNames: if (deployPrivateNetworking) {
    params: {
      name: zoneName
      location: 'global'
      tags: tags
      enableTelemetry: false
      virtualNetworkLinks: [
        {
          name: 'link-${vnetName}'
          virtualNetworkResourceId: vnet!.outputs.resourceId
          registrationEnabled: false
          tags: tags
        }
      ]
    }
  }
]

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the spoke VNet when private networking is enabled.')
output vnetResourceId string? = deployPrivateNetworking ? vnet!.outputs.resourceId : null

@description('ARM resource ID of snet-aca (10.20.0.0/23) when private networking is enabled.')
output acaSubnetResourceId string? = deployPrivateNetworking ? '${vnet!.outputs.resourceId}/subnets/snet-aca' : null

@description('ARM resource ID of snet-apim (10.20.2.0/26) when private networking is enabled.')
output apimSubnetResourceId string? = deployPrivateNetworking ? '${vnet!.outputs.resourceId}/subnets/snet-apim' : null

@description('ARM resource ID of snet-foundry-agents (10.20.3.0/24) when private networking is enabled.')
output foundryAgentsSubnetResourceId string? = deployPrivateNetworking ? '${vnet!.outputs.resourceId}/subnets/snet-foundry-agents' : null

@description('ARM resource ID of snet-pe (10.20.4.0/24) when private networking is enabled.')
output peSubnetResourceId string? = deployPrivateNetworking ? '${vnet!.outputs.resourceId}/subnets/snet-pe' : null

@description('ARM resource ID of privatelink.services.ai.azure.com DNS zone when enabled.')
output dnsZoneFoundryServicesId string? = deployPrivateNetworking ? privateDnsZones[0]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.openai.azure.com DNS zone when enabled.')
output dnsZoneFoundryOpenAiId string? = deployPrivateNetworking ? privateDnsZones[1]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.cognitiveservices.azure.com DNS zone when enabled.')
output dnsZoneCognitiveServicesId string? = deployPrivateNetworking ? privateDnsZones[2]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.search.windows.net DNS zone when enabled.')
output dnsZoneSearchId string? = deployPrivateNetworking ? privateDnsZones[3]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.documents.azure.com DNS zone when enabled.')
output dnsZoneCosmosId string? = deployPrivateNetworking ? privateDnsZones[4]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.redisenterprise.cache.azure.net DNS zone when enabled.')
output dnsZoneRedisId string? = deployPrivateNetworking ? privateDnsZones[5]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.blob.core.windows.net DNS zone when enabled.')
output dnsZoneBlobId string? = deployPrivateNetworking ? privateDnsZones[6]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.azurecr.io DNS zone when enabled.')
output dnsZoneAcrId string? = deployPrivateNetworking ? privateDnsZones[7]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.webpubsub.azure.com DNS zone when enabled.')
output dnsZoneWebPubSubId string? = deployPrivateNetworking ? privateDnsZones[8]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.vaultcore.azure.net DNS zone when enabled.')
output dnsZoneKeyVaultId string? = deployPrivateNetworking ? privateDnsZones[9]!.outputs.resourceId : null

@description('ARM resource ID of privatelink.<region>.azurecontainerapps.io DNS zone when enabled (H-13).')
output dnsZoneContainerAppsId string? = deployPrivateNetworking ? privateDnsZones[10]!.outputs.resourceId : null
