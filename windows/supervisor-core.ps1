function Invoke-PlatformSupervisor {
    param(
        [scriptblock]$StartServices, [scriptblock]$CheckServices,
        [scriptblock]$StopServices, [scriptblock]$WriteState,
        [scriptblock]$Sleep, [int]$MaxRestarts = 3,
        [int]$FailureThreshold = 3, [int]$StableChecks = 60,
        [int]$MaxChecks = 0
    )
    $Restarts = 0
    $Failures = 0
    $HealthyChecks = 0
    $Checks = 0
    $NeedsStart = $true
    while ($MaxChecks -eq 0 -or $Checks -lt $MaxChecks) {
        $Checks++
        if ($NeedsStart) {
            & $WriteState @{ status = 'starting'; restarts = $Restarts }
            try {
                & $StartServices | Out-Null
                $NeedsStart = $false
            } catch {
                $Failures = $FailureThreshold
                & $WriteState @{ status = 'start_failed'; restarts = $Restarts; reason = $_.Exception.Message }
            }
        }
        if (-not $NeedsStart) {
            $Health = & $CheckServices
            if ($Health.ok) {
                $Failures = 0
                $HealthyChecks++
                # Reset the budget only after sustained recovery, not one successful probe.
                if ($HealthyChecks -ge $StableChecks) { $Restarts = 0 }
                & $WriteState @{ status = 'healthy'; restarts = $Restarts; health = $Health }
                & $Sleep 30
                continue
            }
            $Failures++
            $HealthyChecks = 0
            & $WriteState @{ status = 'unhealthy'; restarts = $Restarts; failures = $Failures; health = $Health }
        }
        if ($Failures -ge $FailureThreshold) {
            if ($Restarts -ge $MaxRestarts) {
                & $WriteState @{ status = 'recovery_exhausted'; restarts = $Restarts; manual_recovery_required = $true }
                return 'recovery_exhausted'
            }
            # A failed identity-checked cleanup must never be followed by a second start.
            try { & $StopServices | Out-Null } catch {
                & $WriteState @{ status = 'cleanup_failed'; restarts = $Restarts; reason = $_.Exception.Message }
                return 'cleanup_failed'
            }
            $Restarts++
            $Failures = 0
            $NeedsStart = $true
            & $WriteState @{ status = 'retry_wait'; restarts = $Restarts }
            & $Sleep 60
        } else {
            & $Sleep 30
        }
    }
    return 'test_limit'
}
