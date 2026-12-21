<#
.SYNOPSIS
  Register (or remove) the Windows scheduled task that keeps the dummy email-counting
  agent(s) On Queue by running presence_keeper.py --once every minute.

.EXAMPLE
  .\register_presence_keeper_task.ps1 -UserId e4f3e1ff-5dd5-4bb6-909b-e5eedc5c55e7
  .\register_presence_keeper_task.ps1 -UserId <guid1>,<guid2> -IntervalMinutes 1
  .\register_presence_keeper_task.ps1 -Unregister

  The task runs as the current user, only while that user is logged on (no stored
  password). Output is appended to <workspace>\z-output\email-counting\presence_keeper.log.
#>
[CmdletBinding()]
param(
    [string[]]$UserId,
    [int]$IntervalMinutes = 1,
    [string]$TaskName = "Genesys Presence Keeper",
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if ($Unregister) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
    return
}

if (-not $UserId) { throw "Provide at least one -UserId (GUID)." }

$repoDir = Split-Path -Parent $PSScriptRoot            # ...\genesys-python (holds .env)
$logDir  = Join-Path (Split-Path -Parent $repoDir) "z-output\email-counting"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log     = Join-Path $logDir "presence_keeper.log"
$uv      = (Get-Command uv).Source

$userArgs = ($UserId | ForEach-Object { "--user-id $_" }) -join " "
$command  = "Set-Location '$repoDir'; & '$uv' run python email-counting/presence_keeper.py $userArgs --once --quiet *>> '$log'"

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$command`"" `
    -WorkingDirectory $repoDir

$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

Write-Host "Registered '$TaskName': every $IntervalMinutes min, users: $($UserId -join ', ')"
Write-Host "Log: $log"
Write-Host "Run now:  Start-ScheduledTask -TaskName '$TaskName'"
