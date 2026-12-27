metadata name = 'AI Accelerators Microsoft Fabric Capacity Module'
metadata description = 'Provisions a live Microsoft.Fabric/capacities@2023-11-01 F-SKU capacity in eastus2 for real FabricIQ integration in Caldova (Council Cost #11: covered by RG monthly budget cap and suspendable when idle).'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Entra user UPNs or service principal object IDs granted Fabric Capacity Administrator permissions.')
@minLength(1)
param fabricAdminMembers string[]

@description('Microsoft Fabric capacity SKU name (default F2 in Caldova dev).')
@allowed([
  'F2'
  'F4'
  'F8'
  'F16'
  'F32'
  'F64'
  'F128'
  'F256'
  'F512'
  'F1024'
  'F2048'
])
param fabricSkuName string = 'F2'

@description('Primary policy-allowed Azure region (eastus2).')
param location AllowedAzureLocation

@description('Short region token used in resource names (eus2).')
param regionShort string

@description('Mandatory governance tags enforced by Caldova sredemo-foundation Deny policies.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var sanitizedWorkload string = replace(toLower(workloadName), '-', '')
var sanitizedRegionShort string = replace(toLower(regionShort), '-', '')
var uniqueSuffix string = uniqueString(resourceGroup().id, workloadName, environmentName)

// Microsoft.Fabric/capacities requires lowercase alphanumeric only: ^[a-z][a-z0-9]{2,62}$ (no hyphens)
var capacityName string = take(
  toLower('fab${sanitizedWorkload}${environmentName}${sanitizedRegionShort}${take(uniqueSuffix, 5)}'),
  63
)

var validatedAdminMembers string[] = empty(fabricAdminMembers)
  ? fail('fabricAdminMembers must contain at least one Entra administrator UPN or object ID.')
  : fabricAdminMembers

/* ============================================================================
   Microsoft Fabric Capacity (GA 2023-11-01; FinOps Guardrail via RG Budget Cap)
   Note: Microsoft.Fabric/capacities tracks CU utilization via the Fabric Capacity
   Metrics App rather than classic Microsoft.Insights/metricDefinitions platform
   metrics; FinOps cost alerting is enforced via budget/main.bicep ($1,750/mo dev
   cap at 70/90/100% actual + 100% forecast) and pauseable via ARM suspend action.
   ============================================================================ */

resource fabricCapacity 'Microsoft.Fabric/capacities@2023-11-01' = {
  name: capacityName
  location: location
  tags: tags
  sku: {
    name: fabricSkuName
    tier: 'Fabric'
  }
  properties: {
    administration: {
      members: validatedAdminMembers
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the provisioned Microsoft Fabric capacity.')
output capacityResourceId string = fabricCapacity.id

@description('Lowercase alphanumeric resource name of the Microsoft Fabric capacity.')
output capacityName string = fabricCapacity.name

@description('Provisioned Microsoft Fabric F-SKU name.')
output capacitySkuName string = fabricCapacity.sku.name
