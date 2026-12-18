param(
    [datetime]$At = '09:00',
    [string]$TaskName = 'PrimeMonitorReplay'
)

$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
$script = Join-Path $project 'run_replay.ps1'
if (-not (Test-Path $script)) {
    throw 'run_replay.ps1 not found.'
}
if (-not (Test-Path (Join-Path $project '.venv\Scripts\python.exe'))) {
    throw 'Virtual environment not found. Run uv sync first.'
}
$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy RemoteSigned -File `"$script`"" `
    -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description 'Daily replay of the next unprocessed date' `
    -Force
Get-ScheduledTaskInfo -TaskName $TaskName
