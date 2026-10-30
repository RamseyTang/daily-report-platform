$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root ".run"
New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
$Hasher = [System.Security.Cryptography.SHA256]::Create()
try {
    $Hash = [BitConverter]::ToString($Hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($Root.ToLowerInvariant()))).Replace("-", "").Substring(0, 12)
} finally { $Hasher.Dispose() }
$TaskName = "DailyReportPlatform-$Hash"
$User = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$Shell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$Script = Join-Path $PSScriptRoot "supervise.ps1"
$Action = New-ScheduledTaskAction -Execute $Shell -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -File `"$Script`"" -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Existing -and $Existing.State -eq "Running") {
    Write-Host "[+] Supervisor already running: $TaskName"
    return
}
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Description "Local daily report platform process supervision; no automatic research or live orders." -Force | Out-Null
$TaskName | Set-Content -LiteralPath (Join-Path $RunDir "service-task.txt")
Start-ScheduledTask -TaskName $TaskName
Write-Host "[+] Supervisor task started: $TaskName (current-user logon, localhost only)"
