param([switch]$Offline)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Problems = New-Object System.Collections.Generic.List[string]

$Required = @(
    "backend\.env",
    "backend\data\daily_report.db",
    "backend\legacy\data\positions.json",
    "backend\requirements.txt",
    "frontend\package-lock.json"
)
foreach ($path in $Required) {
    if (-not (Test-Path (Join-Path $Root $path))) { $Problems.Add("Missing $path") }
}

$Db = Join-Path $Root "backend\data\daily_report.db"
if ((Test-Path $Db) -and (Get-Item $Db).Length -eq 0) { $Problems.Add("Main database is empty") }

$EnvFile = Join-Path $Root "backend\.env"
if (Test-Path $EnvFile) {
    $EnvBytes = [System.IO.File]::ReadAllBytes($EnvFile)
    $EnvText = [System.Text.Encoding]::UTF8.GetString($EnvBytes)
    foreach ($key in @("ADMIN_TOKEN", "DATABASE_URL")) {
        if ($EnvText -notmatch "(?m)^${key}=.+$") { $Problems.Add("backend\.env is missing $key") }
    }
}

if (-not $Offline) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/health" -TimeoutSec 5
        if ($health.status -ne "ok") { $Problems.Add("Backend health check did not return ok") }
    } catch { $Problems.Add("Cannot access backend health check") }
}

if ($Problems.Count -gt 0) {
    $Problems | ForEach-Object { Write-Host "[!] $_" }
    exit 1
}
Write-Host "[+] Migration files and runtime status check passed."
