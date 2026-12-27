<#
.SYNOPSIS
    Configures keyless Microsoft Entra OIDC federated credentials and least-privilege RBAC for GitHub Actions Bicep deployments.

.DESCRIPTION
    Scaffolds a zero-secret Microsoft Entra application registration, service principal, GitHub
    Actions federated identity credentials (dev, stg, prod environments), pre-creates target
    resource groups (rg-ai-accel-<env>-eus2) with mandatory Caldova governance tags, and assigns
    strictly least-privilege deployment permissions (H-08):
      1. Narrow subscription-level custom deployment role permitting ONLY ARM deployment
         what-if/validate/write and resource-group read/write (NEVER subscription-wide Contributor
         or Role Based Access Control Administrator).
      2. Resource-group-scoped Contributor ONLY on rg-ai-accel-<env>-eus2.
      3. Resource-group-scoped Role Based Access Control Administrator ONLY on rg-ai-accel-<env>-eus2
         with an Azure ABAC v2.0 --condition restricting RoleDefinitionId strictly to the 13 workload
         data-plane roles and PrincipalType == 'ServicePrincipal' (NEVER Owner, Contributor,
         User Access Administrator, or Role Based Access Control Administrator).

    Supports -WhatIf for read-only dry-run preview before human admin execution and never mutates
    global CLI state (az account set is not used). Zero client secrets or certificates are created.

.PARAMETER GitHubRepository
    Full GitHub owner/repository slug (for example akshata29/agents).

.PARAMETER TenantId
    Microsoft Entra tenant ID.

.PARAMETER SubscriptionId
    Azure subscription ID.

.PARAMETER AppDisplayName
    Entra application display name for the OIDC deployment identity.

.PARAMETER WorkloadName
    Short workload slug used in target resource group naming (rg-ai-<WorkloadName>-<env>-eus2).

.PARAMETER PrimaryLocation
    Primary policy-permitted Azure region (eastus2 or westcentralus).

.PARAMETER OwnerTag
    Mandatory Caldova owner tag value applied when pre-creating target resource groups.

.PARAMETER Environments
    GitHub deployment environments to federate and scope RBAC for. Defaults to dev, stg, prod.
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')]
    [string]$GitHubRepository,

    [Parameter(Mandatory = $true)]
    [guid]$TenantId,

    [Parameter(Mandatory = $true)]
    [guid]$SubscriptionId,

    [Parameter()]
    [string]$AppDisplayName = 'sp-github-oidc-ai-accelerators',

    [Parameter()]
    [string]$WorkloadName = 'accel',

    [Parameter()]
    [ValidateSet('eastus2', 'westcentralus')]
    [string]$PrimaryLocation = 'eastus2',

    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$OwnerTag,

    [Parameter()]
    [ValidateSet('dev', 'stg', 'prod')]
    [string[]]$Environments = @('dev', 'stg', 'prod')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-AzChecked {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$Context
    )
    $output = & az @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI command failed during '$Context' (exit code $LASTEXITCODE)."
    }
    return $output
}

$issuer = 'https://token.actions.githubusercontent.com'
$audience = 'api://AzureADTokenExchange'
$subscriptionScope = "/subscriptions/$SubscriptionId"
$regionShort = if ($PrimaryLocation -eq 'eastus2') { 'eus2' } else { 'wcus' }

# Exact 13 workload data-plane role definition GUIDs assigned by modules/keyvault and modules/rbac.
# Explicitly EXCLUDES Owner (8e3af657-...), Contributor (b24988ac-...), User Access Administrator (18d7d88d-...),
# and Role Based Access Control Administrator (f58310d9-...).
$allowedWorkloadDataPlaneRoleGuids = @(
    '4633458b-17de-408a-b874-0445c86b69e6', # Key Vault Secrets User
    '3913510d-42f4-4e42-8a64-420c390055eb', # Monitoring Metrics Publisher
    'a97b65f3-24c7-4388-baec-2e87135dc908', # Cognitive Services User
    '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd', # Cognitive Services OpenAI User
    '53ca6127-db72-4b80-b1b0-d745d6d5456d', # Azure AI User
    'f2dc8367-1007-4938-bd23-fe263f013447', # Cognitive Services Speech User
    '1407120a-92aa-4202-b7e9-c0e197c71c8f', # Search Index Data Reader
    '8ebe5a00-799e-43f5-93ac-243d3dce84a7', # Search Index Data Contributor
    '7ca78c08-252a-4471-8644-bb5ff32d4ba0', # Search Service Contributor
    'ba92f5b4-2d11-453d-a403-e96b0029c9fe', # Storage Blob Data Contributor
    '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1', # Storage Blob Data Reader
    '7f951dda-4ed3-4680-a7ca-43fe172d538d', # AcrPull
    '12cf5a90-567b-43ae-8102-96cf46c7d9b4'  # Web PubSub Service Owner
)
$guidListLiteral = $allowedWorkloadDataPlaneRoleGuids -join ', '

$abacRoleCondition = @"
(
 (
  !(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})
 )
 OR
 (
  @Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {$guidListLiteral}
  AND
  @Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}
 )
)
AND
(
 (
  !(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})
 )
 OR
 (
  @Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {$guidListLiteral}
 )
)
"@.Trim()
# Azure CLI is invoked through az.cmd on Windows, which truncates arguments at the first newline.
# Collapse the multi-line ABAC condition to a single line (semantics are whitespace-insensitive).
$abacRoleCondition = ($abacRoleCondition -replace '\s*\r?\n\s*', ' ').Trim()

# Tenant guard: `az ad` commands act on the tenant of the subscription's login context, so verify it
# matches -TenantId before anything is created (never mutates global CLI state; no `az account set`).
$resolvedTenant = (Invoke-AzChecked -Context 'resolve subscription tenant' -Arguments @('account', 'show', '--subscription', $SubscriptionId, '--query', 'tenantId', '-o', 'tsv')).Trim()
if ($resolvedTenant -ne $TenantId) {
    throw "Subscription $SubscriptionId belongs to tenant $resolvedTenant, not $TenantId. Run 'az login --tenant $TenantId' first; refusing to create Entra objects in the wrong tenant."
}
$loggedInTenant = (Invoke-AzChecked -Context 'resolve current Graph tenant' -Arguments @('account', 'show', '--query', 'tenantId', '-o', 'tsv')).Trim()
if ($loggedInTenant -ne $TenantId) {
    throw "Current az context tenant is $loggedInTenant (expected $TenantId); 'az ad' would target the wrong tenant. Sign in to the target tenant first."
}

Write-Host "Target Tenant       : $TenantId"
Write-Host "Target Subscription : $SubscriptionId"
Write-Host "GitHub Repository   : $GitHubRepository"
Write-Host "Entra App Name      : $AppDisplayName"

if ($PSCmdlet.ShouldProcess($AppDisplayName, 'Create or resolve Entra Application + Service Principal (zero secrets)')) {
    $existingAppId = Invoke-AzChecked -Context 'list Entra app' -Arguments @('ad', 'app', 'list', '--display-name', $AppDisplayName, '--query', '[0].appId', '-o', 'tsv')
    if ([string]::IsNullOrWhiteSpace($existingAppId)) {
        $appId = (Invoke-AzChecked -Context 'create Entra app' -Arguments @('ad', 'app', 'create', '--display-name', $AppDisplayName, '--query', 'appId', '-o', 'tsv')).Trim()
        Write-Host "Created Entra Application: $appId"
    }
    else {
        $appId = $existingAppId.Trim()
        Write-Host "Reusing existing Entra Application: $appId"
    }

    $appObjectId = (Invoke-AzChecked -Context 'show Entra app' -Arguments @('ad', 'app', 'show', '--id', $appId, '--query', 'id', '-o', 'tsv')).Trim()
    $spObjectId = Invoke-AzChecked -Context 'list Service Principal' -Arguments @('ad', 'sp', 'list', '--filter', "appId eq '$appId'", '--query', '[0].id', '-o', 'tsv')
    if ([string]::IsNullOrWhiteSpace($spObjectId)) {
        $spObjectId = (Invoke-AzChecked -Context 'create Service Principal' -Arguments @('ad', 'sp', 'create', '--id', $appId, '--query', 'id', '-o', 'tsv')).Trim()
        Write-Host "Created Service Principal: $spObjectId"
    }
    else {
        $spObjectId = $spObjectId.Trim()
    }
}
else {
    $appId = '<preview-app-client-id>'
    $appObjectId = '<preview-app-object-id>'
    $spObjectId = '<preview-sp-object-id>'
}

$subjects = New-Object System.Collections.Generic.List[hashtable]
foreach ($envName in $Environments) {
    $subjects.Add(@{
            Name    = "gh-env-$envName"
            Subject = "repo:${GitHubRepository}:environment:${envName}"
            Desc    = "GitHub Actions OIDC federation for $GitHubRepository ($envName environment)"
        })
}

foreach ($cred in $subjects) {
    if ($PSCmdlet.ShouldProcess($cred.Subject, "Ensure OIDC federated credential '$($cred.Name)'")) {
        $existingFed = Invoke-AzChecked -Context "list federated credential $($cred.Name)" -Arguments @('ad', 'app', 'federated-credential', 'list', '--id', $appObjectId, '--query', "[?name=='$($cred.Name)'].name | [0]", '-o', 'tsv')
        if ([string]::IsNullOrWhiteSpace($existingFed)) {
            $payload = @{
                name        = $cred.Name
                issuer      = $issuer
                subject     = $cred.Subject
                description = $cred.Desc
                audiences   = @($audience)
            } | ConvertTo-Json -Compress
            $tempJson = Join-Path ([System.IO.Path]::GetTempPath()) "oidc-$($cred.Name).json"
            try {
                [System.IO.File]::WriteAllText($tempJson, $payload)
                Invoke-AzChecked -Context "create federated credential $($cred.Name)" -Arguments @('ad', 'app', 'federated-credential', 'create', '--id', $appObjectId, '--parameters', "@$tempJson") | Out-Null
                Write-Host "Created federated credential: $($cred.Name) -> $($cred.Subject)"
            }
            finally {
                Remove-Item -LiteralPath $tempJson -ErrorAction SilentlyContinue
            }
        }
        else {
            Write-Host "Federated credential already exists: $($cred.Name)"
        }
    }
}

# 1. Narrow subscription-level custom deployment role (what-if/validate/deployments metadata + RG read/write ONLY; H-08).
$subDeployRoleName = "AI Accelerators Subscription Deployment Operator ($SubscriptionId)"
if ($PSCmdlet.ShouldProcess("$subscriptionScope ($subDeployRoleName)", "Ensure narrow subscription deployment custom role and assign to OIDC SP $spObjectId")) {
    $existingCustomRoleId = Invoke-AzChecked -Context 'lookup custom deployment role' -Arguments @(
        'role', 'definition', 'list',
        '--subscription', $SubscriptionId,
        '--custom-role-only', 'true',
        '--name', $subDeployRoleName,
        '--query', '[0].name', '-o', 'tsv'
    )
    if ([string]::IsNullOrWhiteSpace($existingCustomRoleId)) {
        $roleDefJson = @{
            Name             = $subDeployRoleName
            IsCustom         = $true
            Description      = 'Least-privilege subscription deployment metadata & resource-group write operator for AI Accelerators OIDC workflows (H-08).'
            Actions          = @(
                'Microsoft.Resources/deployments/read',
                'Microsoft.Resources/deployments/write',
                'Microsoft.Resources/deployments/validate/action',
                'Microsoft.Resources/deployments/whatIf/action',
                'Microsoft.Resources/deployments/exportTemplate/action',
                'Microsoft.Resources/deployments/operations/read',
                'Microsoft.Resources/deployments/operationstatuses/read',
                'Microsoft.Resources/subscriptions/read',
                'Microsoft.Resources/subscriptions/resourceGroups/read',
                'Microsoft.Resources/subscriptions/resourceGroups/write'
            )
            NotActions       = @()
            DataActions      = @()
            NotDataActions   = @()
            AssignableScopes = @($subscriptionScope)
        } | ConvertTo-Json -Depth 5
        $tempRoleFile = Join-Path ([System.IO.Path]::GetTempPath()) "oidc-sub-deploy-role-$SubscriptionId.json"
        try {
            [System.IO.File]::WriteAllText($tempRoleFile, $roleDefJson)
            Invoke-AzChecked -Context 'create custom subscription deployment role' -Arguments @(
                'role', 'definition', 'create',
                '--subscription', $SubscriptionId,
                '--role-definition', "@$tempRoleFile"
            ) | Out-Null
            Write-Host "Created narrow custom role: $subDeployRoleName"
        }
        finally {
            Remove-Item -LiteralPath $tempRoleFile -ErrorAction SilentlyContinue
        }
    }

    Invoke-AzChecked -Context 'assign narrow subscription deployment role' -Arguments @(
        'role', 'assignment', 'create',
        '--subscription', $SubscriptionId,
        '--assignee-object-id', $spObjectId,
        '--assignee-principal-type', 'ServicePrincipal',
        '--role', $subDeployRoleName,
        '--scope', $subscriptionScope
    ) | Out-Null
    Write-Host "Ensured narrow custom deployment role on $subscriptionScope"
}

# 2. Per-environment RG creation + RG-scoped Contributor + ABAC-constrained Role Based Access Control Administrator (H-08).
foreach ($envName in $Environments) {
    $rgName = "rg-ai-$WorkloadName-$envName-$regionShort"
    $rgScope = "$subscriptionScope/resourceGroups/$rgName"

    if ($PSCmdlet.ShouldProcess($rgScope, "Ensure target Resource Group '$rgName' ($PrimaryLocation) with mandatory Caldova tags")) {
        Invoke-AzChecked -Context "create resource group $rgName" -Arguments @(
            'group', 'create',
            '--subscription', $SubscriptionId,
            '--name', $rgName,
            '--location', $PrimaryLocation,
            '--tags', "owner=$OwnerTag", "tier=$envName", 'service=ai-accelerators'
        ) | Out-Null
        Write-Host "Ensured Resource Group: $rgName ($PrimaryLocation)"
    }

    if ($PSCmdlet.ShouldProcess("$rgScope (Contributor)", "Assign RG-scoped 'Contributor' to OIDC SP $spObjectId")) {
        Invoke-AzChecked -Context "assign RG Contributor on $rgName" -Arguments @(
            'role', 'assignment', 'create',
            '--subscription', $SubscriptionId,
            '--assignee-object-id', $spObjectId,
            '--assignee-principal-type', 'ServicePrincipal',
            '--role', 'Contributor',
            '--scope', $rgScope
        ) | Out-Null
        Write-Host "Ensured RG-scoped 'Contributor' on $rgScope"
    }

    if ($PSCmdlet.ShouldProcess("$rgScope (ABAC-constrained Role Based Access Control Administrator)", "Assign ABAC-constrained RBAC Administrator (13 workload data-plane roles only) to OIDC SP $spObjectId")) {
        Invoke-AzChecked -Context "assign ABAC-constrained RBAC Administrator on $rgName" -Arguments @(
            'role', 'assignment', 'create',
            '--subscription', $SubscriptionId,
            '--assignee-object-id', $spObjectId,
            '--assignee-principal-type', 'ServicePrincipal',
            '--role', 'Role Based Access Control Administrator',
            '--scope', $rgScope,
            '--condition-version', '2.0',
            '--condition', $abacRoleCondition,
            '--description', 'H-08 ABAC-constrained to 13 workload data-plane ServicePrincipal role assignments; excludes Owner, Contributor, UAA, and RBAC Admin.'
        ) | Out-Null
        Write-Host "Ensured ABAC-constrained 'Role Based Access Control Administrator' on $rgScope"
    }
}

Write-Host ''
Write-Host 'Configure Protected GitHub Environments (dev, stg, prod) with >=1 Required Reviewer BEFORE running deploy-bicep.yml!' -ForegroundColor Yellow
Write-Host 'Configure these GitHub repository/environment VARIABLES (not secrets):' -ForegroundColor Cyan
Write-Host "  AZURE_CLIENT_ID       = $appId"
Write-Host "  AZURE_TENANT_ID       = $TenantId"
Write-Host "  AZURE_SUBSCRIPTION_ID = $SubscriptionId"
