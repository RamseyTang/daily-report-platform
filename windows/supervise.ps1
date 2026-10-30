$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root ".run"
New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
. (Join-Path $PSScriptRoot "process-state.ps1")
. (Join-Path $PSScriptRoot "supervisor-core.ps1")
$LastStatus = ''
$CurrentRestarts = 0
function Write-SupervisorState($State) {
    if ($State.ContainsKey('restarts')) { $script:CurrentRestarts = $State.restarts }
    else { $State.restarts = $script:CurrentRestarts }
    $State.checked_at = Get-Date -Format o
    $State.supervisor_pid = $PID
    $Temp = Join-Path $RunDir "supervisor-state.$PID.tmp"
    $State | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Temp -Encoding UTF8
    Move-Item -LiteralPath $Temp -Destination (Join-Path $RunDir 'supervisor-state.json') -Force
    if ($State.status -ne $script:LastStatus) {
        ($State | ConvertTo-Json -Depth 6 -Compress) | Add-Content -LiteralPath (Join-Path $RunDir 'supervisor.log') -Encoding UTF8
        $script:LastStatus = $State.status
    }
}
$Lock = $null
try {
    $Lock = [System.IO.File]::Open((Join-Path $RunDir "supervisor.lock"), "OpenOrCreate", "ReadWrite", "None")
} catch {
    exit 0
}
try {
    "$(Get-Date -Format o) supervisor starting" | Add-Content -LiteralPath (Join-Path $RunDir "supervisor.log")
    $Outcome = Invoke-PlatformSupervisor -StartServices {
        & (Join-Path $PSScriptRoot 'start.ps1') -OnProgress {
            param($Phase) Write-SupervisorState @{ status = 'starting'; phase = $Phase }
        }
    } -StopServices {
        & (Join-Path $PSScriptRoot 'stop.ps1') -Quiet -KeepSupervisor -Reason 'supervisor_recovery'
    } -CheckServices {
        $Backend = Get-OwnedProcess 'backend' $RunDir
        $Frontend = Get-OwnedProcess 'frontend' $RunDir
        $ApiOk = $false
        $WebOk = $false
        if ($Backend) {
            try { $ApiOk = (Invoke-RestMethod 'http://127.0.0.1:8000/api/health' -TimeoutSec 3).status -eq 'ok' } catch {}
        }
        if ($Frontend) {
            try { $WebOk = (Invoke-WebRequest 'http://127.0.0.1:5173' -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200 } catch {}
        }
        @{ ok = ($ApiOk -and $WebOk); backend_owned = [bool]$Backend; frontend_owned = [bool]$Frontend; api_ok = $ApiOk; web_ok = $WebOk }
    } -WriteState { param($State) Write-SupervisorState $State } -Sleep { param($Seconds) Start-Sleep -Seconds $Seconds }
    # Recovery is bounded here; do not multiply it by Task Scheduler retries.
    if ($Outcome -ne 'test_limit') { exit 0 }
} catch {
    "$(Get-Date -Format o) $($_.Exception.Message)" | Add-Content -LiteralPath (Join-Path $RunDir "supervisor.log")
    Write-SupervisorState @{ status = 'supervisor_failed'; reason = $_.Exception.Message }
    exit 1
} finally {
    if ($Lock) { $Lock.Dispose() }
}
