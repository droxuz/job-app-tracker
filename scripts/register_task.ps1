# Registers a Windows scheduled task that runs scripts\run_daily.ps1 every day.
# Usage (PowerShell):  .\scripts\register_task.ps1 -Time "09:00"
param([string]$Time = "09:00")
$script = Join-Path $PSScriptRoot "run_daily.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "JobTracker Daily" -Action $action -Trigger $trigger -Settings $settings -Force
Write-Host "Scheduled 'JobTracker Daily' at $Time. It runs only while you're signed in; StartWhenAvailable catches up after sleep."
