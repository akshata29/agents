<#
.SYNOPSIS
    Scans repository files (tracked + untracked-not-ignored) for committed secrets.

.DESCRIPTION
    Pattern-based secret scan used by CI and by Gate G0. Prints only the file, line number
    and rule name for a finding - never the matched value. Exit code 0 = clean, 1 = findings.

    Allowlist: a line containing the marker `secret-scan:allow` is skipped, and the
    placeholder values listed in $PlaceholderRegex are never flagged.

.PARAMETER Root
    Repository root. Defaults to the parent of the scripts folder.

.PARAMETER Paths
    Optional list of repo-relative files/directories to restrict the scan to (comma-separated is
    accepted so `pwsh -File ... -Paths a,b,c` works). Default: the whole repository.
#>
[CmdletBinding()]
param(
    [string]$Root,
    [string[]]$Paths
)

$ErrorActionPreference = 'Stop'
if (-not $Root) { $Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }
Set-Location $Root

$Rules = @(
    @{ Name = 'private-key-block';        Pattern = '-----BEGIN (RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----' },
    @{ Name = 'azure-storage-account-key'; Pattern = 'AccountKey=[A-Za-z0-9+/=]{40,}' },
    @{ Name = 'azure-sas-signature';      Pattern = '[?&]sig=[A-Za-z0-9%+/=]{30,}' },
    @{ Name = 'connection-string-secret'; Pattern = '(SharedAccessKey|InstrumentationKey)=[A-Za-z0-9+/=-]{20,}' },
    @{ Name = 'cosmos-account-key';       Pattern = 'AccountEndpoint=https?://[^;]+;AccountKey=[A-Za-z0-9+/=]{20,}' },
    @{ Name = 'openai-style-key';         Pattern = '\bsk-[A-Za-z0-9]{32,}\b' },
    @{ Name = 'github-token';             Pattern = '\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b' },
    @{ Name = 'bearer-jwt';               Pattern = 'eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}' },
    @{ Name = 'hardcoded-credential';     Pattern = '(?i)\b(api[_-]?key|apikey|client[_-]?secret|password|passwd|secret[_-]?key|subscription[_-]?key)\b["'']?\s*[:=]\s*["''][A-Za-z0-9+/_=.-]{24,}["'']' }
)

# Obvious non-secret placeholders.
$PlaceholderRegex = '(?i)(your[_-]|<[^>]+>|\$\{|example|placeholder|changeme|xxxx|\*{4,}|dummy|fake|sample|redacted|test[_-]?key)'
$ExcludeDirRegex  = '(^|/)(\.git|\.venv[^/]*|node_modules|__pycache__|\.pytest_cache|\.ruff_cache|dist|build|\.copilot-tracking)(/|$)'
$ExcludeFileRegex = '(?i)\.(png|jpg|jpeg|gif|ico|pdf|mp3|wav|mp4|zip|woff2?|ttf|lock|parquet|pyc|docx|xlsx|pptx|bin)$|package-lock\.json$'

# Tracked files plus untracked files that are not ignored.
$files = @(git ls-files --cached --others --exclude-standard 2>$null)
if ($files.Count -eq 0) {
    Write-Warning 'git ls-files returned nothing; falling back to a directory walk.'
    $files = Get-ChildItem -Recurse -File -Force | ForEach-Object { Resolve-Path -Relative $_.FullName } | ForEach-Object { $_ -replace '^\.\\', '' -replace '\\', '/' }
}

$findings = New-Object System.Collections.Generic.List[string]

# Optional path restriction (-Paths a,b,c). A missing path is an error so a typo cannot pass silently.
if ($Paths) {
    $scopes = @($Paths | ForEach-Object { $_ -split ',' } | Where-Object { $_ } | ForEach-Object { ($_ -replace '\\', '/').Trim('/') })
    foreach ($s in $scopes) {
        if (-not (Test-Path -LiteralPath $s)) { throw "verify_secrets: -Paths entry not found: $s" }
    }
    $files = @($files | Where-Object {
            $p = $_ -replace '\\', '/'
            foreach ($s in $scopes) { if ($p -eq $s -or $p.StartsWith("$s/")) { return $true } }
            return $false
        })
}

foreach ($rel in $files) {
    $path = $rel -replace '\\', '/'
    if ($path -match $ExcludeDirRegex -or $path -match $ExcludeFileRegex) { continue }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }

    # Real env files must never be committed (templates are fine).
    if ($path -match '(^|/)\.env(\.[^/]+)?$' -and $path -notmatch '\.(example|sample|template)$') {
        $findings.Add("${path}: env-file-present (rule env-file)")
        continue
    }

    $lineNo = 0
    try { $lines = [System.IO.File]::ReadAllLines((Resolve-Path -LiteralPath $path)) } catch { continue }
    foreach ($line in $lines) {
        $lineNo++
        if ($line.Length -gt 4000) { continue }
        if ($line -match 'secret-scan:allow') { continue }
        foreach ($rule in $Rules) {
            if ($line -match $rule.Pattern) {
                if ($line -match $PlaceholderRegex) { continue }
                $findings.Add("${path}:${lineNo}: $($rule.Name)")
                break
            }
        }
    }
}

# CI workflow files must not reference repository secrets (zero-secret CI contract).
foreach ($wf in @(Get-ChildItem -Path '.github/workflows' -Include '*.yml', '*.yaml' -File -ErrorAction SilentlyContinue)) {
    $n = 0
    foreach ($line in [System.IO.File]::ReadAllLines($wf.FullName)) {
        $n++
        if ($line -match '\$\{\{\s*secrets\.(?!GITHUB_TOKEN)') {
            $findings.Add(".github/workflows/$($wf.Name):${n}: workflow-references-secret")
        }
    }
}

if ($findings.Count -gt 0) {
    Write-Host "Secret scan FAILED: $($findings.Count) finding(s) (values intentionally not printed)" -ForegroundColor Red
    $findings | ForEach-Object { Write-Host "  $_" }
    exit 1
}
Write-Host "Secret scan OK: $($files.Count) candidate files scanned, no findings."
exit 0
