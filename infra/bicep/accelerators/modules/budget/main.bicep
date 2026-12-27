metadata name = 'AI Accelerators Consumption Budget & FinOps Metric Alerts'
metadata description = 'Deploys RG-scoped Microsoft.Consumption/budgets (70/90/100% actual + 100% forecast) and H-11 metricAlerts for hitl_approval_audit storage growth and APIM 429/token-limit spikes.'

import { EnvironmentTier, MandatoryResourceTags } from '../../types.bicep'

/* ============================================================================
   Parameters
   ============================================================================ */

@description('ARM resource ID of the Azure Monitor Action Group receiving budget and metric alert notifications.')
param actionGroupId string

@description('ARM resource ID of the APIM AI Gateway monitored for HTTP 429 / token-limit spikes (H-11b).')
param apimResourceId string

@description('Email addresses to receive budget alert notifications (at least one required by Consumption API).')
@minLength(1)
param budgetContactEmails string[]

@description('Monthly USD spending cap for the environment resource group ($1,500 dev, $2,750 stg, $5,000 prod).')
@minValue(100)
param budgetMonthlyAmountUsd int

@description('ISO-8601 first-of-month UTC start date for the monthly budget period (for example 2026-12-01T00:00:00Z).')
param budgetStartDate string

@description('ARM resource ID of cosmos-accel-state-* monitored for hitl_approval_audit storage growth (H-11a).')
param cosmosStateResourceId string

@description('Deployment environment tier.')
param environmentName EnvironmentTier

@description('Mandatory governance tags applied to Azure Monitor metricAlert resources.')
param tags MandatoryResourceTags

@description('Short workload identifier used in resource names.')
param workloadName string

/* ============================================================================
   Variables
   ============================================================================ */

var contactGroups string[] = [actionGroupId]
// 5 GiB warning cap in dev/stg; 20 GiB warning cap in prod for no-TTL hitl_approval_audit container
var hitlStorageBytesThreshold int = environmentName == 'prod' ? 21474836480 : 5368709120
var apim429SpikeThreshold int = environmentName == 'prod' ? 100 : 25

/* ============================================================================
   1. Monthly Consumption Budget (AVM Portfolio Gap: Microsoft.Consumption/budgets)
   ============================================================================ */

resource monthlyBudget 'Microsoft.Consumption/budgets@2024-08-01' = {
  name: 'budget-ai-accel-${environmentName}-monthly'
  properties: {
    category: 'Cost'
    amount: budgetMonthlyAmountUsd
    timeGrain: 'Monthly'
    timePeriod: {
      startDate: budgetStartDate
    }
    notifications: {
      actual70: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 70
        thresholdType: 'Actual'
        contactEmails: budgetContactEmails
        contactGroups: contactGroups
      }
      actual90: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 90
        thresholdType: 'Actual'
        contactEmails: budgetContactEmails
        contactGroups: contactGroups
      }
      actual100: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 100
        thresholdType: 'Actual'
        contactEmails: budgetContactEmails
        contactGroups: contactGroups
      }
      forecast100: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 100
        thresholdType: 'Forecasted'
        contactEmails: budgetContactEmails
        contactGroups: contactGroups
      }
    }
  }
}

/* ============================================================================
   2. Council Cost-Manager Metric Alerts (H-11a & H-11b)
   ============================================================================ */

resource hitlAuditStorageGrowthAlert 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'ma-cosmos-hitl-audit-storage-${workloadName}-${environmentName}'
  location: 'global'
  tags: tags
  properties: {
    description: 'Alerts when immutable hitl_approval_audit Cosmos container (no TTL per COND-PRIV-04) exceeds storage budget threshold (H-11a).'
    severity: 2
    enabled: true
    scopes: [
      cosmosStateResourceId
    ]
    evaluationFrequency: 'PT1H'
    windowSize: 'PT6H'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'HitlApprovalAuditDataUsageBytes'
          metricNamespace: 'Microsoft.DocumentDB/databaseAccounts'
          metricName: 'DataUsage'
          operator: 'GreaterThan'
          threshold: hitlStorageBytesThreshold
          timeAggregation: 'Maximum'
          dimensions: [
            {
              name: 'DatabaseName'
              operator: 'Include'
              values: [
                'accelerator_state'
              ]
            }
            {
              name: 'CollectionName'
              operator: 'Include'
              values: [
                'hitl_approval_audit'
              ]
            }
          ]
        }
      ]
    }
    actions: [
      {
        actionGroupId: actionGroupId
      }
    ]
  }
}

resource apimRateAndTokenSpikeAlert 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: 'ma-apim-429-token-spike-${workloadName}-${environmentName}'
  location: 'global'
  tags: tags
  properties: {
    description: 'Alerts on APIM HTTP 429 per-app rate-limit and llm-token-limit quota spikes (H-11b).'
    severity: 2
    enabled: true
    scopes: [
      apimResourceId
    ]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'ApimGateway429Spike'
          metricNamespace: 'Microsoft.ApiManagement/service'
          metricName: 'Requests'
          operator: 'GreaterThan'
          threshold: apim429SpikeThreshold
          timeAggregation: 'Total'
          dimensions: [
            {
              name: 'GatewayResponseCode'
              operator: 'Include'
              values: [
                '429'
              ]
            }
          ]
        }
      ]
    }
    actions: [
      {
        actionGroupId: actionGroupId
      }
    ]
  }
}

/* ============================================================================
   Outputs
   ============================================================================ */

@description('ARM resource ID of the monthly consumption budget.')
output budgetId string = monthlyBudget.id

@description('Name of the monthly consumption budget.')
output budgetName string = monthlyBudget.name

@description('ARM resource ID of the hitl_approval_audit Cosmos storage growth alert (H-11a).')
output hitlStorageAlertId string = hitlAuditStorageGrowthAlert.id

@description('ARM resource ID of the APIM 429/token-limit spike alert (H-11b).')
output apim429SpikeAlertId string = apimRateAndTokenSpikeAlert.id
