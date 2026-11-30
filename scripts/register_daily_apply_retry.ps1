<#
.SYNOPSIS
    Register, inspect or remove the daily auto-apply retry scheduled task.

.DESCRIPTION
    Applications left `prepared` because the daily LLM cap was reached are
    applied the next day by scripts/daily_apply_retry.py. The cap resets at UTC
    midnight; the default 03:00 local start is after that in every European
    timezone. Task Scheduler rather than an in-process scheduler, for the same
    reason as the weekly capture: it must run whether or not the app is up.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\register_daily_apply_retry.ps1
    powershell -ExecutionPolicy Bypass -File scripts\register_daily_apply_retry.ps1 -Action Status
    powershell -ExecutionPolicy Bypass -File scripts\register_daily_apply_retry.ps1 -Action RunNow
    powershell -ExecutionPolicy Bypass -File scripts\register_daily_apply_retry.ps1 -Action Remove
#>

[CmdletBinding()]
param(
    [ValidateSet('Install', 'Status', 'Remove', 'RunNow')]
    [string]$Action = 'Install',

    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$Time = '03:00'
)

$ErrorActionPreference = 'Stop'
$TaskName    = 'CareerRevolution-DailyApplyRetry'
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PythonExe   = Join-Path $ProjectRoot 'venv\Scripts\python.exe'
$ScriptPath  = Join-Path $ProjectRoot 'scripts\daily_apply_retry.py'

function Show-Status {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) { Write-Host "Not installed." -ForegroundColor Yellow; return }
    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    $meaning = switch ($info.LastTaskResult) {
        0 { 'completed (or nothing waiting)' }
        1 { 'FAILED - see logs\daily_apply_retry.log' }
        2 { 'skipped - an apply browser was already running' }
        4 { 'skipped - not enough of today''s LLM budget left' }
        267011 { 'has not run yet' }
        default { "code $($info.LastTaskResult)" }
    }
    Write-Host "Task:        $TaskName" -ForegroundColor Green
    Write-Host "State:       $($task.State)"
    Write-Host "Last run:    $($info.LastRunTime)"
    Write-Host "Next run:    $($info.NextRunTime)"
    Write-Host "Last result: $meaning"
}

switch ($Action) {
    'Status' { Show-Status; break }
    'Remove' {
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed $TaskName." -ForegroundColor Green
        } else { Write-Host "$TaskName is not installed." -ForegroundColor Yellow }
        break
    }
    'RunNow' { Start-ScheduledTask -TaskName $TaskName; Write-Host "Triggered $TaskName."; break }
    'Install' {
        if (-not (Test-Path $PythonExe)) { throw "Virtualenv Python not found at $PythonExe." }
        $taskAction = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ScriptPath`"" -WorkingDirectory $ProjectRoot
        $taskTrigger = New-ScheduledTaskTrigger -Daily -At $Time
        $taskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd `
            -ExecutionTimeLimit (New-TimeSpan -Hours 3) -MultipleInstances IgnoreNew
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Set-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $taskTrigger -Settings $taskSettings | Out-Null
            Write-Host "Updated $TaskName." -ForegroundColor Green
        } else {
            Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $taskTrigger -Settings $taskSettings `
                -Description "Career Revolution: apply to applications left 'prepared' by the daily LLM cap. Log: logs\daily_apply_retry.log" `
                -RunLevel Limited | Out-Null
            Write-Host "Registered $TaskName (daily at $Time)." -ForegroundColor Green
        }
        Show-Status
        break
    }
}
