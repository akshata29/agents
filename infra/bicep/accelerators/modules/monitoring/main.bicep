metadata name = 'AI Accelerators Monitoring & OTLP Telemetry Module'
metadata description = 'Provisions Log Analytics (90-day retention cap per COND-PRIV-08) and workspace-linked Application Insights via AVM.'

import { AllowedAzureLocation, EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('Notification email list for Azure Monitor FinOps, quota, and ingestion alerts.')
@minLength(1)
param alertContactEmails string[]

@description('Daily ingestion quota cap in GiB for the Log Analytics workspace.')
param dailyQuotaGb int

@description('Whether an Azure Monitor Private Link Scope (AMPLS) is attached to the spoke VNet. Defaults to false so Entra-authenticated OTLP ingestion (disableLocalAuth: true) remains reachable when deployPrivateNetworking is true (H-12).')
param enableAmpls bool = false

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Optional existing Azure Monitor Action Group resource ID. When omitted, a dedicated regional-tagged Action Group is created.')
param existingActionGroupId string?

@description('Primary Azure region for observability resources.')
param location AllowedAzureLocation

@description('Short region token used in resource names (for example eus2).')
param regionShort string

@description('Mandatory governance tags applied to Log Analytics, Application Insights, Action Group, and alert rules.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var lawName string = 'law-${workloadName}-${environmentName}-${regionShort}'
var appiName string = 'appi-${workloadName}-${environmentName}-${regionShort}'
var publicAccessMode 'Disabled' | 'Enabled' = enableAmpls ? 'Disabled' : 'Enabled'

/* ============================================================================
   AVM Modules
   ============================================================================ */

module logAnalytics 'br/public:avm/res/operational-insights/workspace:0.16.2' = {
  params: {
    name: lawName
    location: location
    skuName: 'PerGB2018'
    dataRetention: 90
    dailyQuotaGb: string(dailyQuotaGb)
    publicNetworkAccessForIngestion: publicAccessMode
    publicNetworkAccessForQuery: publicAccessMode
    tags: tags
    enableTelemetry: false
  }
}

module appInsights 'br/public:avm/res/insights/component:0.8.0' = {
  params: {
    name: appiName
    location: location
    workspaceResourceId: logAnalytics.outputs.resourceId
    applicationType: 'web'
    kind: 'web'
    disableLocalAuth: true
    retentionInDays: 90
    publicNetworkAccessForIngestion: publicAccessMode
    publicNetworkAccessForQuery: publicAccessMode
    tags: tags
    enableTelemetry: false
  }
}

/* ============================================================================
   Action Group & Telemetry Ingestion Drop Scheduled Query Alert (H-11c)
   ============================================================================ */

resource alertActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = if (empty(existingActionGroupId)) {
  name: 'ag-ai-${workloadName}-${environmentName}'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: take('aiacc${environmentName}', 12)
    enabled: true
    emailReceivers: [
      for (email, idx) in alertContactEmails: {
        name: 'finops-recipient-${idx}'
        emailAddress: email
        useCommonAlertSchema: true
      }
    ]
  }
}

var effectiveActionGroupId string = !empty(existingActionGroupId) ? existingActionGroupId! : alertActionGroup!.id

resource telemetryIngestionDropAlert 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = {
  name: 'sqr-telemetry-ingestion-drop-${workloadName}-${environmentName}-${regionShort}'
  location: location
  tags: tags
  properties: {
    displayName: 'AI Accelerators Telemetry Ingestion Drop (${environmentName})'
    description: 'Fires when Log Analytics / Application Insights telemetry ingestion drops to zero across a 6-hour evaluation window (H-11c).'
    severity: environmentName == 'prod' ? 2 : 3
    enabled: environmentName != 'dev'
    evaluationFrequency: 'PT1H'
    windowSize: 'PT6H'
    scopes: [
      logAnalytics.outputs.resourceId
    ]
    criteria: {
      allOf: [
        {
          query: 'Usage | where TimeGenerated > ago(6h) | summarize TotalIngestedMb = sum(Quantity)'
          timeAggregation: 'Maximum'
          metricMeasureColumn: 'TotalIngestedMb'
          operator: 'LessThanOrEqual'
          threshold: 0
          failingPeriods: {
            numberOfEvaluationPeriods: 1
            minFailingPeriodsToAlert: 1
          }
        }
      ]
    }
    actions: {
      actionGroups: [
        effectiveActionGroupId
      ]
    }
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the Azure Monitor Action Group wired to FinOps and platform alerts.')
output actionGroupId string = effectiveActionGroupId

@description('ARM resource ID of the telemetry ingestion drop scheduled query alert (H-11c).')
output ingestionDropAlertId string = telemetryIngestionDropAlert.id

@description('ARM resource ID of the Log Analytics workspace.')
output logAnalyticsResourceId string = logAnalytics.outputs.resourceId

@description('Customer ID (workspace GUID) of the Log Analytics workspace.')
output logAnalyticsCustomerId string = logAnalytics.outputs.logAnalyticsWorkspaceId

@description('Resource name of the Log Analytics workspace.')
output logAnalyticsName string = logAnalytics.outputs.name

@description('ARM resource ID of the workspace-linked Application Insights component.')
output appInsightsResourceId string = appInsights.outputs.resourceId

@description('Resource name of the Application Insights component.')
output appInsightsName string = appInsights.outputs.name

@description('Application Insights OTLP connection string (keyless Entra auth enforced via disableLocalAuth: true).')
output appInsightsConnectionString string = appInsights.outputs.connectionString

@description('Application Insights instrumentation key (for APIM logger integration).')
output appInsightsInstrumentationKey string = appInsights.outputs.instrumentationKey
