$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$candidates = @(
    (Join-Path $PSScriptRoot '.venv\Scripts\python.exe'),
    (Join-Path $PSScriptRoot 'venv\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\..\.venv-finagent-maf128\Scripts\python.exe'),
    (Join-Path $PSScriptRoot '..\..\.venv-maf128\Scripts\python.exe')
)
$python = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) {
    throw 'No backend Python environment found. Install the documented backend requirements first.'
}
if (-not (Test-Path -LiteralPath '.env')) {
    throw 'backend\.env is missing. Configure it using .env.template before starting.'
}

$commonSource = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\accelerator_common\src'))
$env:PYTHONPATH = if ($env:PYTHONPATH) {
    "$commonSource$([System.IO.Path]::PathSeparator)$env:PYTHONPATH"
} else {
    $commonSource
}

Write-Host 'Starting FinAgent backend on http://127.0.0.1:8000'
& $python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
exit $LASTEXITCODE
