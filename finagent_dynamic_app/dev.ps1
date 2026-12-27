$ErrorActionPreference = 'Stop'

$backend = Join-Path $PSScriptRoot 'backend\start.ps1'
$frontend = Join-Path $PSScriptRoot 'frontend\start.ps1'
$mcp = Join-Path $PSScriptRoot 'backend\mcp_servers\start.ps1'
$backendDir = Join-Path $PSScriptRoot 'backend'
$python = @(
    (Join-Path $backendDir '.venv\Scripts\python.exe'),
    (Join-Path $backendDir 'venv\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\.venv-finagent-maf128\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\.venv-maf128\Scripts\python.exe')
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) { throw 'No backend Python environment found.' }
foreach ($port in 8000, 8001, 5173) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use; stop the existing service before starting FinAgent."
    }
}

$bytes = [byte[]]::new(32)
[System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$env:MCP_API_KEY = [Convert]::ToHexString($bytes)
$bytes = [byte[]]::new(32)
[System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
$env:FINAGENT_LOCAL_BACKEND_SECRET = [Convert]::ToHexString($bytes)
$env:YAHOO_FINANCE_MCP_URL = 'http://127.0.0.1:8001/mcp'
function Stop-OwnedTree([int]$rootId) {
    $children = Get-CimInstance Win32_Process -Filter "ParentProcessId=$rootId"
    foreach ($child in $children) { Stop-OwnedTree ([int]$child.ProcessId) }
    Stop-Process -Id $rootId -ErrorAction SilentlyContinue
}
function Wait-ForProbe([string]$module, $process) {
    Push-Location $backendDir
    try {
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            $process.Refresh()
            if ($process.HasExited) { return $false }
            & $python -m $module 2>$null
            if ($LASTEXITCODE -eq 0) { return $true }
            Start-Sleep -Seconds 1
        }
        return $false
    } finally {
        Pop-Location
    }
}

$backendProcess = $null
$mcpProcess = $null
try {
    $backendProcess = Start-Process pwsh -ArgumentList '-File', "`"$backend`"" -PassThru
    if (-not (Wait-ForProbe 'app.infra.local_backend_probe' $backendProcess)) {
        throw 'The local backend failed its per-launch identity and readiness check.'
    }
    $mcpProcess = Start-Process pwsh -ArgumentList '-File', "`"$mcp`"" -PassThru
    if (-not (Wait-ForProbe 'mcp_servers.probe' $mcpProcess)) {
        throw 'Yahoo MCP did not pass its authenticated protocol readiness check.'
    }
    $frontendProcess = Start-Process pwsh -ArgumentList '-File', "`"$frontend`"" -PassThru
    Start-Sleep -Seconds 2
    $frontendProcess.Refresh()
    if ($frontendProcess.HasExited) { throw 'The local frontend failed to start.' }
} catch {
    if ($frontendProcess) { Stop-OwnedTree $frontendProcess.Id }
    if ($mcpProcess) { Stop-OwnedTree $mcpProcess.Id }
    if ($backendProcess) { Stop-OwnedTree $backendProcess.Id }
    throw
}

Write-Host 'FinAgent servers are starting in separate windows.'
Write-Host 'Frontend: use the private browser session opened by the frontend launcher.'
Write-Host 'Backend:  http://127.0.0.1:8000'
Write-Host 'Yahoo MCP: http://127.0.0.1:8001/mcp (authenticated)'
Write-Host 'Check both windows for startup or service-access errors.'
