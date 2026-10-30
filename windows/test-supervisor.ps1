$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'supervisor-core.ps1')
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
function New-Fixture { @{ starts = 0; stops = 0; probes = 0; states = [Collections.Generic.List[object]]::new(); sleeps = [Collections.Generic.List[int]]::new() } }

$F = New-Fixture
$Result = Invoke-PlatformSupervisor -StartServices { $F.starts++ } -StopServices { $F.stops++ } -CheckServices {
    $F.probes++; @{ ok = ($F.probes -gt 3) }
} -WriteState { param($S) $F.states.Add($S) } -Sleep { param($N) $F.sleeps.Add($N) } -MaxChecks 5
Assert ($F.starts -eq 2 -and $F.stops -eq 1) 'Persistent failure must cause exactly one paired recovery.'
Assert ($F.states[-1].status -eq 'healthy') 'Recovery must finish healthy.'
Assert ($F.sleeps.Contains(60)) 'Recovery must back off.'

$F = New-Fixture
$Result = Invoke-PlatformSupervisor -StartServices { $F.starts++; throw 'simulated startup failure' } -StopServices { $F.stops++ } -CheckServices { throw 'not expected' } -WriteState { param($S) $F.states.Add($S) } -Sleep {} -MaxChecks 10
Assert ($Result -eq 'recovery_exhausted' -and $F.starts -eq 4 -and $F.stops -eq 3) 'Initial attempt plus at most three restarts required.'

$F = New-Fixture
$Result = Invoke-PlatformSupervisor -StartServices { $F.starts++ } -StopServices { throw 'identity mismatch' } -CheckServices { @{ ok = $false } } -WriteState { param($S) $F.states.Add($S) } -Sleep {} -MaxChecks 5
Assert ($Result -eq 'cleanup_failed' -and $F.starts -eq 1) 'Do not start duplicate services after failed cleanup.'

$F = New-Fixture
$Result = Invoke-PlatformSupervisor -StartServices { $F.starts++ } -StopServices { $F.stops++ } -CheckServices {
    $F.probes++; @{ ok = ($F.probes % 2 -eq 0) }
} -WriteState { param($S) $F.states.Add($S) } -Sleep {} -MaxChecks 8
Assert ($F.starts -eq 1 -and $F.stops -eq 0) 'Isolated probe failures must not restart services.'

$F = New-Fixture
$Result = Invoke-PlatformSupervisor -StartServices { $F.starts++ } -StopServices { $F.stops++ } -CheckServices {
    $F.probes++; @{ ok = ($F.probes -in @(2, 3)) }
} -WriteState { param($S) $F.states.Add($S) } -Sleep {} -MaxChecks 5 -MaxRestarts 1 -FailureThreshold 1 -StableChecks 2
Assert ($F.starts -eq 3 -and $F.stops -eq 2) 'Sustained healthy interval must reset retry budget.'
Write-Host 'PASS: recovery, exhaustion, identity guard, transient failure, sustained recovery.'
