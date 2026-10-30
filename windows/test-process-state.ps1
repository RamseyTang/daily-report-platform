$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "process-state.ps1")
$TestDir = Join-Path (Split-Path -Parent $PSScriptRoot) ".run\process-state-test"
New-Item -ItemType Directory -Force -Path $TestDir | Out-Null
$Current = Get-Process -Id $PID
Save-OwnedProcess $Current "test" $TestDir
if ((Get-OwnedProcess "test" $TestDir).Id -ne $PID) {
    throw "Matching PID and creation time was not recognized."
}
$StateFile = Join-Path $TestDir "test.process.json"
@{ pid = $PID; startUtcTicks = "0" } | ConvertTo-Json | Set-Content -LiteralPath $StateFile
if (Get-OwnedProcess "test" $TestDir) {
    throw "Mismatched creation time was incorrectly accepted."
}
Remove-Item -LiteralPath $StateFile
if (Get-OwnedProcess "test" $TestDir) {
    throw "Missing identity file was incorrectly accepted."
}
Write-Host "[+] Process identity tests passed; no processes were stopped."
