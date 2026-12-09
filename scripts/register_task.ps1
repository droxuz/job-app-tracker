# Registers two Windows scheduled tasks: a morning run (Gmail sync, discovery, apply queue)
# and an evening Gmail sync.
# Usage (PowerShell):  .\scripts\register_task.ps1 -Morning "06:00" -Evening "18:00"
#        WSL checkout:  .\scripts\register_task.ps1 -Wsl "/home/you/job-app-tracker"
param([string]$Morning = "06:00", [string]$Evening = "18:00", [string]$Wsl = "")
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries
foreach ($run in @(@{Name = "JobTracker Morning"; Time = $Morning; Arg = ""},
                   @{Name = "JobTracker Evening"; Time = $Evening; Arg = "evening"})) {
    if ($Wsl) {
        $action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-e $Wsl/scripts/run_daily.sh $($run.Arg)"
    } else {
        $script = Join-Path $PSScriptRoot "run_daily.ps1"
        $flag = if ($run.Arg) { "-Evening" } else { "" }
        $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`" $flag"
    }
    $trigger = New-ScheduledTaskTrigger -Daily -At $run.Time
    Register-ScheduledTask -TaskName $run.Name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "Scheduled '$($run.Name)' at $($run.Time)."
}
Unregister-ScheduledTask -TaskName "JobTracker Daily" -Confirm:$false -ErrorAction SilentlyContinue
Write-Host "Tasks run only while you're signed in; StartWhenAvailable catches up after sleep."
