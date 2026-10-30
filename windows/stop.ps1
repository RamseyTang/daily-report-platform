param([switch]$Quiet, [switch]$KeepSupervisor, [string]$Reason = 'operator_requested')

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root ".run"
. (Join-Path $PSScriptRoot "process-state.ps1")
New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
@{ at = (Get-Date -Format o); event = 'stop_requested'; reason = $Reason; user = [Environment]::UserName; keep_supervisor = [bool]$KeepSupervisor } |
    ConvertTo-Json -Compress | Add-Content -LiteralPath (Join-Path $RunDir 'service-events.jsonl') -Encoding UTF8

if (-not $KeepSupervisor) {
    $TaskFile = Join-Path $RunDir "service-task.txt"
    if (Test-Path -LiteralPath $TaskFile) {
        $TaskName = (Get-Content -LiteralPath $TaskFile -Raw).Trim()
        $Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($Task) {
            Disable-ScheduledTask -InputObject $Task | Out-Null
            Stop-ScheduledTask -InputObject $Task
        }
    }
}

foreach ($name in @("frontend", "backend")) {
    $PidFile = Join-Path $RunDir "$name.pid"
    $Owned = Get-OwnedProcess $name $RunDir
    if ($Owned) {
        if (-not $Quiet) { Write-Host "[*] Stopping $name (PID $($Owned.Id))..." }
        & taskkill.exe /PID $Owned.Id /T /F *> $null
        if ($LASTEXITCODE -ne 0 -and (Get-OwnedProcess $name $RunDir)) {
            throw "Could not stop owned $name process."
        }
    } elseif ((Test-Path -LiteralPath $PidFile) -and -not (Test-Path -LiteralPath (Join-Path $RunDir "$name.process.json"))) {
        $LegacyId = Get-Content -LiteralPath $PidFile | Select-Object -First 1
        if ($LegacyId -and (Get-Process -Id $LegacyId -ErrorAction SilentlyContinue)) {
            throw "Refusing to stop legacy PID $LegacyId without a matching process creation record. Verify it manually."
        }
    }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $RunDir "$name.process.json") -Force -ErrorAction SilentlyContinue
}

if (-not $Quiet) { Write-Host "[+] Services stopped." }
