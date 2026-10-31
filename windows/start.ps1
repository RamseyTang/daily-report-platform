param([string]$BindHost = "127.0.0.1", [switch]$Restart, [scriptblock]$OnProgress,
    [ValidateRange(1, 1800)][int]$StartupTimeoutSeconds = 1800)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root ".run"
$BackendDir = Join-Path $Root "backend"
$FrontendDir = Join-Path $Root "frontend"
$Python = Join-Path $BackendDir ".venv\Scripts\python.exe"
. (Join-Path $PSScriptRoot "process-state.ps1")

$ProcessPath = if ($env:Path) { $env:Path } else { $env:PATH }
[Environment]::SetEnvironmentVariable("PATH", $null, "Process")
[Environment]::SetEnvironmentVariable("Path", $ProcessPath, "Process")

if (-not (Test-Path $Python)) {
    throw "Windows virtual environment is missing. Run .\windows\setup.ps1 first."
}
if (-not (Test-Path (Join-Path $FrontendDir "node_modules"))) {
    throw "Frontend dependencies are missing. Run .\windows\setup.ps1 first."
}

New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
if (-not $Restart -and (Get-OwnedProcess "backend" $RunDir) -and (Get-OwnedProcess "frontend" $RunDir)) {
    try {
        $Health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/health" -TimeoutSec 3
        $Front = Invoke-WebRequest -Uri "http://127.0.0.1:5173" -UseBasicParsing -TimeoutSec 3
        if ($Health.status -eq "ok" -and $Front.StatusCode -eq 200) {
            Write-Host "[+] Already running: http://127.0.0.1:5173"
            return
        }
    } catch {}
    throw "Owned services exist but are unhealthy. Inspect logs before using -Restart."
}
& (Join-Path $PSScriptRoot "stop.ps1") -Quiet -KeepSupervisor -Reason 'startup_cleanup'

$Stamp = Get-Date -Format "yyyyMMdd_HHmmss_fff"
foreach ($LogName in @("backend.stdout.log", "backend.stderr.log", "frontend.stdout.log", "frontend.stderr.log")) {
    $LogPath = Join-Path $RunDir $LogName
    if (Test-Path -LiteralPath $LogPath) {
        Move-Item -LiteralPath $LogPath -Destination (Join-Path $RunDir "$Stamp.$LogName")
    }
}

foreach ($port in @(8000, 5173)) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use. Confirm it is not another program before starting."
    }
}

# p7 A4 (ASCII only: Windows PowerShell 5 reads BOM-less files as ANSI): effective Windows defaults below
# intentionally differ from app/config.py Settings defaults (all off): TRIGGER_MONITOR=1, DAILY_KLINE_SYNC=1,
# FACTOR_WARMUP=1, RESEARCH_OBSERVER=1 (kept on during holdout; observe only). An existing env var wins.
# Check effective values via GET /api/health -> runtime_flags.
$env:TRIGGER_MONITOR_ENABLED = if ($env:TRIGGER_MONITOR_ENABLED) { $env:TRIGGER_MONITOR_ENABLED } else { "1" }
$env:TRIGGER_MONITOR_INTERVAL_SEC = if ($env:TRIGGER_MONITOR_INTERVAL_SEC) { $env:TRIGGER_MONITOR_INTERVAL_SEC } else { "60" }
$env:DAILY_KLINE_SYNC_ENABLED = if ($env:DAILY_KLINE_SYNC_ENABLED) { $env:DAILY_KLINE_SYNC_ENABLED } else { "1" }
$env:DAILY_KLINE_SYNC_AFTER = if ($env:DAILY_KLINE_SYNC_AFTER) { $env:DAILY_KLINE_SYNC_AFTER } else { "15:30" }
$env:DAILY_KLINE_FACTOR_WARMUP_ENABLED = if ($env:DAILY_KLINE_FACTOR_WARMUP_ENABLED) { $env:DAILY_KLINE_FACTOR_WARMUP_ENABLED } else { "1" }
$env:RESEARCH_OBSERVER_ENABLED = if ($env:RESEARCH_OBSERVER_ENABLED) { $env:RESEARCH_OBSERVER_ENABLED } else { "1" }

if ($BindHost -eq "0.0.0.0") {
    Write-Warning "The service will be exposed on the LAN. Confirm ADMIN_TOKEN is configured and Windows Firewall rules are intentional."
}

Write-Host "[*] Starting backend..."
$Backend = Start-Process -FilePath $Python `
    -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", $BindHost, "--port", "8000") `
    -WorkingDirectory $BackendDir -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $RunDir "backend.stdout.log") `
    -RedirectStandardError (Join-Path $RunDir "backend.stderr.log")
$Backend.Id | Set-Content (Join-Path $RunDir "backend.pid")
Save-OwnedProcess $Backend "backend" $RunDir

$Ready = $false
$StartupClock = [Diagnostics.Stopwatch]::StartNew()
while ($StartupClock.Elapsed.TotalSeconds -lt $StartupTimeoutSeconds) {
    if ($OnProgress) { & $OnProgress 'backend' }
    if ($Backend.HasExited) { throw "Backend startup failed. Check .run\backend.stderr.log." }
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/health" -TimeoutSec 2
        if ($health.status -eq "ok") { $Ready = $true; break }
    } catch {}
    Start-Sleep -Seconds 1
}
if (-not $Ready) {
    & (Join-Path $PSScriptRoot "stop.ps1") -Quiet -KeepSupervisor
    throw "Backend readiness deadline exceeded ($StartupTimeoutSeconds seconds). Check .run logs."
}

Write-Host "[*] Starting frontend..."
$Frontend = Start-Process -FilePath "npm.cmd" `
    -ArgumentList @("run", "dev", "--", "--host", $BindHost, "--port", "5173") `
    -WorkingDirectory $FrontendDir -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $RunDir "frontend.stdout.log") `
    -RedirectStandardError (Join-Path $RunDir "frontend.stderr.log")
$Frontend.Id | Set-Content (Join-Path $RunDir "frontend.pid")
Save-OwnedProcess $Frontend "frontend" $RunDir

$FrontendReady = $false
$StartupClock.Restart()
while ($StartupClock.Elapsed.TotalSeconds -lt 60) {
    if ($OnProgress) { & $OnProgress 'frontend' }
    if ($Frontend.HasExited) { break }
    try {
        $Response = Invoke-WebRequest -Uri "http://127.0.0.1:5173" -UseBasicParsing -TimeoutSec 2
        if ($Response.StatusCode -eq 200) { $FrontendReady = $true; break }
    } catch {}
    Start-Sleep -Seconds 1
}
if (-not $FrontendReady) {
    & (Join-Path $PSScriptRoot "stop.ps1") -Quiet -KeepSupervisor
    throw "Frontend startup failed. Check .run logs."
}

Write-Host "[+] Started: http://127.0.0.1:5173"
Write-Host "    Stop services: .\windows\stop.ps1"
