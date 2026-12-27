$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Test-Path -LiteralPath 'node_modules')) {
    throw 'Frontend dependencies are missing. Run npm install in this directory first.'
}

Write-Host 'Starting FinAgent frontend; a private local browser session will open.'
Write-Host 'Local requests use your existing Azure CLI delegated sign-in.'
& npm.cmd run dev:local
exit $LASTEXITCODE
