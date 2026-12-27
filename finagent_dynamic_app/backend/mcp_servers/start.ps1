$ErrorActionPreference = 'Stop'
$backend = Split-Path $PSScriptRoot -Parent
Set-Location $backend

$candidates = @(
    (Join-Path $backend '.venv\Scripts\python.exe'),
    (Join-Path $backend 'venv\Scripts\python.exe'),
    (Join-Path $backend '..\..\.venv-finagent-maf128\Scripts\python.exe'),
    (Join-Path $backend '..\..\.venv-maf128\Scripts\python.exe')
)
$python = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) { throw 'No backend Python environment found.' }
if (-not $env:MCP_API_KEY) { throw 'MCP_API_KEY is required. Start the local stack with dev.ps1.' }

Write-Host 'Starting authenticated Yahoo MCP on http://127.0.0.1:8001/mcp'
& $python -m mcp_servers.main
exit $LASTEXITCODE
