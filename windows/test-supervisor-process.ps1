$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'supervisor-core.ps1')
$Shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$Fixture = @{ child = $null; starts = 0; probes = 0; crashed = $false; states = [Collections.Generic.List[object]]::new() }
function Stop-TestChild {
    $Child = $Fixture.child
    if ($Child -and -not $Child.HasExited) {
        $Current = Get-Process -Id $Child.Id -ErrorAction SilentlyContinue
        if ($Current -and $Current.StartTime.ToUniversalTime().Ticks -eq $Child.StartTime.ToUniversalTime().Ticks) {
            Stop-Process -Id $Child.Id -Force
            $Child.WaitForExit()
        }
    }
}
try {
    $Result = Invoke-PlatformSupervisor -StartServices {
        $Fixture.starts++
        $Fixture.child = Start-Process $Shell -ArgumentList '-NoProfile -NonInteractive -Command Start-Sleep -Seconds 60' -PassThru -WindowStyle Hidden
    } -CheckServices {
        $Fixture.probes++
        if (-not $Fixture.crashed) {
            Stop-TestChild
            $Fixture.crashed = $true
        }
        @{ ok = (-not $Fixture.child.HasExited) }
    } -StopServices { Stop-TestChild } -WriteState { param($State) $Fixture.states.Add($State) } -Sleep {} -FailureThreshold 1 -MaxChecks 3
    if ($Fixture.starts -ne 2 -or $Fixture.states[-1].status -ne 'healthy') { throw 'Isolated process recovery failed.' }
    Write-Host 'PASS: an isolated child process exited and was restarted exactly once; production services untouched.'
} finally { Stop-TestChild }
