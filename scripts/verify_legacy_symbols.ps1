<#
.SYNOPSIS
    Inventories pre-GA ("legacy") Microsoft Agent Framework / Foundry symbols still used in the repo.

.DESCRIPTION
    Part of Gate G0 (P00-T02). Counts occurrences of each legacy symbol per app so every later
    phase can prove the count goes to zero. By default this is informational (exit 0). With
    -FailOnFound the script exits 1 when any legacy symbol is found in a path listed in
    -MustBeCleanPaths (used from P02 onward, per migrated app).

.PARAMETER Root
    Repository root. Defaults to the parent of the scripts folder.

.PARAMETER FailOnFound
    Fail when legacy symbols are present in -MustBeCleanPaths.

.PARAMETER MustBeCleanPaths
    Repo-relative path prefixes that must contain no legacy symbols (with -FailOnFound).

.PARAMETER JsonOut
    Optional path to write the inventory as JSON.
#>
[CmdletBinding()]
param(
    [string]$Root,
    [switch]$FailOnFound,
    [string[]]$MustBeCleanPaths = @(),
    [string]$JsonOut
)

$ErrorActionPreference = 'Stop'
if (-not $Root) { $Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }
Set-Location $Root

# symbol -> regex. Each is a pre-GA symbol/pattern from the MAF 1.28 migration table.
$Symbols = [ordered]@{
    'ChatAgent'                    = '\bChatAgent\b'
    'ChatMessage'                  = '\bChatMessage\b'
    'agent_framework.azure'        = 'agent_framework\.azure\b'
    'AzureAIClient'                = '\bAzureAI(Agent)?Client\b'
    'AzureOpenAIChatClient'        = '\bAzureOpenAIChatClient\b'
    'AgentRunResponse'             = '\bAgentRunResponse(Update)?\b'
    'AgentThread'                  = '\bAgentThread\b'
    'AgentRunContext'              = '\bAgentRunContext\b'
    'WorkflowOutputEvent'          = '\bWorkflowOutputEvent\b'
    'Role-enum'                    = '\bfrom agent_framework import\b[^\n]*\bRole\b'
    'TextContent'                  = '\bTextContent\b'
    'setup_observability'          = '\bsetup_observability\b'
    'builder-participants-fluent'  = '\.participants\('
    'Magentic-fluent'              = '\.with_standard_manager\(|\bMagenticCallbackMode\b'
    'chat_client-kwarg'            = '\bchat_client\s*='
    'thread-kwarg'                 = '\bthread\s*=\s*(thread|None)\b'
    'create_agent'                 = '\.create_agent\('
    'azure-ai-agents'              = '\bazure\.ai\.agents\b'
    'azure-ai-inference'           = '\bazure\.ai\.inference\b'
    'agent-framework-azure-ai'     = 'agent-framework-azure-ai\b'
    'Logger-structlog-kwargs-risk' = 'LOGGER\.(exception|info|warning|error)\([^)]*\b(plan_id|session_id|step_id)\s*='
}

$ExcludeDirRegex = '(^|/)(\.git|\.venv[^/]*|node_modules|__pycache__|\.pytest_cache|\.ruff_cache|dist|build|\.copilot-tracking|backend_dotnet|frontend)(/|$)'
$files = @(git ls-files --cached --others --exclude-standard -- '*.py' '*.txt' '*.toml' 2>$null) |
    ForEach-Object { $_ -replace '\\', '/' } |
    Where-Object { $_ -notmatch $ExcludeDirRegex -and $_ -notmatch '^scripts/' -and $_ -notmatch '^docs/' -and $_ -notmatch '^outputs/' -and $_ -notmatch '^accelerator_common/' }

$apps = 'finagent_dynamic_app', 'deep_research_app', 'advisor_productivity_app', 'patterns', 'finagent_app', 'multimodal_insights_app'
$inventory = [ordered]@{}
foreach ($a in $apps) { $inventory[$a] = [ordered]@{} }
$byFile = @{}

foreach ($f in $files) {
    $app = ($f -split '/')[0]
    if (-not $inventory.Contains($app)) { continue }
    if (-not (Test-Path -LiteralPath $f -PathType Leaf)) { continue }
    $text = [System.IO.File]::ReadAllText((Resolve-Path -LiteralPath $f))
    foreach ($k in $Symbols.Keys) {
        $m = [regex]::Matches($text, $Symbols[$k])
        if ($m.Count -gt 0) {
            $inventory[$app][$k] = [int]($inventory[$app][$k]) + $m.Count
            $byFile[$f] = [int]($byFile[$f]) + $m.Count
        }
    }
}

Write-Host '== Legacy symbol inventory (occurrences per app) =='
foreach ($a in $apps) {
    $total = ($inventory[$a].Values | Measure-Object -Sum).Sum
    Write-Host ("{0,-28} total={1}" -f $a, [int]$total)
    foreach ($k in $inventory[$a].Keys) { Write-Host ("    {0,-30} {1}" -f $k, $inventory[$a][$k]) }
}

if ($JsonOut) {
    $obj = [ordered]@{ generated = (Get-Date).ToString('o'); apps = $inventory; files_with_hits = $byFile.Count }
    $dir = Split-Path -Parent $JsonOut
    if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Force $dir | Out-Null }
    $obj | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 $JsonOut
    Write-Host "wrote $JsonOut"
}

if ($FailOnFound) {
    $bad = @()
    foreach ($p in $MustBeCleanPaths) {
        $pp = ($p -replace '\\', '/').TrimEnd('/') + '/'
        $bad += $byFile.Keys | Where-Object { ($_ + '/') -like "$pp*" -or $_ -like "$pp*" }
    }
    if ($bad.Count -gt 0) {
        Write-Host "FAIL: legacy symbols present in clean paths:" -ForegroundColor Red
        $bad | Sort-Object -Unique | ForEach-Object { Write-Host "  $_" }
        exit 1
    }
}
exit 0
