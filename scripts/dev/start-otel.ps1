<#
.SYNOPSIS
    Start the LOCAL-ONLY OpenTelemetry Collector (and optionally the Aspire Dashboard) and prime
    a dev shell for local telemetry.

.DESCRIPTION
    Replaces the console-only startotel.bat (which hard-coded D:\repos\agent_foundation). Every path
    is resolved from this script's location, so it works from any checkout. startotel.bat is kept
    untouched until P06 (rollback rule).

    * Collector config : <repo>/otel-collector-config.yaml (loopback bind, scrub, basic debug).
    * Collector binary : -CollectorPath, $env:OTELCOL_PATH, otelcol / otelcol-contrib on PATH, or the
      default '<ProgramFiles>\OpenTelemetry Collector\otelcol.exe'.
    * Aspire Dashboard : optional container (-WithAspire), UI http://localhost:18888, OTLP :18889.

    Production NEVER uses the Collector: it exports directly to Application Insights with the Azure
    Monitor distro (EC-27). ENABLE_SENSITIVE_DATA=true is permitted only in this local profile and
    only with synthetic data.

.PARAMETER SetEnv
    Also export OBS_ENVIRONMENT=local, OBS_EXPORT_MODE=local and OTEL_EXPORTER_OTLP_ENDPOINT for
    THIS PowerShell session (dot-source the script: . .\scripts\dev\start-otel.ps1 -SetEnv -NoCollector).

.PARAMETER NoCollector
    Do not start the Collector (use with -SetEnv to just prepare the shell).

.PARAMETER WithAspire
    Start the Aspire Dashboard container (requires Docker).

.PARAMETER ValidateOnly
    Run the Collector's `validate` against the config and exit.

.EXAMPLE
    pwsh -NoProfile -File scripts\dev\start-otel.ps1 -WithAspire
#>
[CmdletBinding()]
param(
    [string]$CollectorPath,
    [switch]$WithAspire,
    [switch]$SetEnv,
    [switch]$NoCollector,
    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$configPath = Join-Path $repoRoot 'otel-collector-config.yaml'

if (-not (Test-Path -LiteralPath $configPath)) {
    throw "Collector config not found: $configPath"
}

if ($SetEnv) {
    $env:OBS_ENVIRONMENT = 'local'
    $env:OBS_EXPORT_MODE = 'local'
    $env:OTEL_EXPORTER_OTLP_ENDPOINT = 'http://localhost:4317'
    Write-Host 'Local telemetry profile set for this session (OBS_ENVIRONMENT=local, OTLP -> localhost:4317).'
    Write-Host 'ENABLE_SENSITIVE_DATA=true is allowed ONLY here and ONLY with synthetic data; it is off by default.'
}

function Resolve-Collector {
    param([string]$Explicit)
    $candidates = @($Explicit, $env:OTELCOL_PATH) | Where-Object { $_ }
    foreach ($c in $candidates) { if (Test-Path -LiteralPath $c) { return (Resolve-Path -LiteralPath $c).Path } }
    foreach ($name in 'otelcol', 'otelcol-contrib') {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    $default = Join-Path ${env:ProgramFiles} 'OpenTelemetry Collector\otelcol.exe'
    if (Test-Path -LiteralPath $default) { return $default }
    return $null
}

if ($WithAspire) {
    $docker = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $docker) {
        Write-Warning 'Docker not found; skipping the Aspire Dashboard.'
    }
    else {
        Write-Host 'Starting Aspire Dashboard (UI http://localhost:18888, OTLP/gRPC :18889)...'
        # Verify image/ports at first use (observability plan 3.2 note); dashboard auth is the developer's choice.
        docker run --rm -d --name accel-aspire -p 127.0.0.1:18888:18888 -p 127.0.0.1:18889:18889 `
            mcr.microsoft.com/dotnet/aspire-dashboard:latest | Out-Null
    }
}

if ($NoCollector) { return }

$collector = Resolve-Collector -Explicit $CollectorPath
if (-not $collector) {
    throw 'OpenTelemetry Collector not found. Install otelcol, set $env:OTELCOL_PATH, or pass -CollectorPath.'
}

if ($ValidateOnly) {
    & $collector validate --config $configPath
    exit $LASTEXITCODE
}

Write-Host "Collector : $collector"
Write-Host "Config    : $configPath"
Write-Host 'Listening : OTLP gRPC 127.0.0.1:4317, HTTP 127.0.0.1:4318 (loopback only)'
& $collector --config $configPath
