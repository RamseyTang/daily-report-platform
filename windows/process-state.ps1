function Save-OwnedProcess($Process, [string]$Name, [string]$RunDir) {
    @{
        pid = $Process.Id
        startUtcTicks = $Process.StartTime.ToUniversalTime().Ticks.ToString()
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $RunDir "$Name.process.json")
}

function Get-OwnedProcess([string]$Name, [string]$RunDir) {
    $StateFile = Join-Path $RunDir "$Name.process.json"
    if (-not (Test-Path -LiteralPath $StateFile)) { return $null }
    $State = Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json
    $Process = Get-Process -Id $State.pid -ErrorAction SilentlyContinue
    if ($Process -and $Process.StartTime.ToUniversalTime().Ticks.ToString() -eq $State.startUtcTicks) {
        return $Process
    }
    return $null
}
