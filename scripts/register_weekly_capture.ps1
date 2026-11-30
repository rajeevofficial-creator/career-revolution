<#
.SYNOPSIS
    Register, inspect or remove the weekly job-capture scheduled task.

.DESCRIPTION
    The 7-day freshness model assumes the catalogue is refreshed weekly. This
    installs the Windows Scheduled Task that actually does it, invoking
    scripts/weekly_capture.py.

    Windows Task Scheduler rather than an in-process scheduler, deliberately:
    an APScheduler inside FastAPI dies with the app, and the capture must run
    whether or not the app happens to be up.

    Idempotent — re-running updates the existing task instead of creating a
    duplicate.

.PARAMETER Action
    Install (default), Status, Remove, or RunNow.

.PARAMETER DayOfWeek
    Day to run. Default Monday, so the week starts with fresh postings.

.PARAMETER Time
    24h start time, default 06:00 — before the working day, and outside the
    hours when target sites are busiest.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1
    powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action Status
    powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action RunNow
    powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -DayOfWeek Sunday -Time 22:00
    powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action Remove
#>

[CmdletBinding()]
param(
    [ValidateSet('Install', 'Status', 'Remove', 'RunNow')]
    [string]$Action = 'Install',

    [ValidateSet('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday')]
    [string]$DayOfWeek = 'Sunday',

    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$Time = '05:00',

    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$MorningTime = '07:00',

    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$EveningTime = '19:00',

    [ValidateSet('TwiceDaily', 'WeeklyOnly')]
    [string]$ScheduleMode = 'TwiceDaily'
)

$ErrorActionPreference = 'Stop'
$TaskName = 'CareerRevolution-WeeklyCapture'

# Resolve the project root from this script's location, so the task works no
# matter where the repo lives or which directory it is invoked from.
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PythonExe   = Join-Path $ProjectRoot 'venv\Scripts\python.exe'
$ScriptPath  = Join-Path $ProjectRoot 'scripts\weekly_capture.py'

function Assert-Prerequisites {
    if (-not (Test-Path $PythonExe)) {
        throw "Virtualenv Python not found at $PythonExe. Create the venv first."
    }
    if (-not (Test-Path $ScriptPath)) {
        throw "Capture script not found at $ScriptPath."
    }
}

function Show-Status {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Host "Not installed." -ForegroundColor Yellow
        Write-Host "  Install with: powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1"
        return
    }

    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host "Task:        $TaskName" -ForegroundColor Green
    Write-Host "State:       $($task.State)"
    Write-Host "Last run:    $($info.LastRunTime)"
    Write-Host "Next run:    $($info.NextRunTime)"

    # weekly_capture.py returns meaningful codes; translate them rather than
    # making the operator look them up.
    $code = $info.LastTaskResult
    $meaning = switch ($code) {
        0       { 'completed' }
        1       { 'FAILED - see logs\weekly_capture.log' }
        2       { 'skipped - another capture run was already in flight' }
        3       { 'misconfigured - no active sources' }
        267009  { 'currently running' }
        267011  { 'has not run yet' }
        267014  { 'terminated by the user or the 4h time limit' }
        default { "unrecognised code $code" }
    }
    Write-Host "Last result: $code  ($meaning)"

    foreach ($t in $task.Triggers) {
        if ($t.StartBoundary) {
            Write-Host "Trigger:     weekly from $($t.StartBoundary)"
        }
    }
}

switch ($Action) {

    'Status' { Show-Status; break }

    'Remove' {
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed $TaskName." -ForegroundColor Green
        } else {
            Write-Host "$TaskName is not installed - nothing to remove." -ForegroundColor Yellow
        }
        break
    }

    'RunNow' {
        if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
            throw "$TaskName is not installed. Run with -Action Install first."
        }
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "Triggered $TaskName." -ForegroundColor Green
        Write-Host "A full run takes roughly 10-20 minutes. Follow it with:"
        Write-Host "  Get-Content logs\weekly_capture.log -Tail 20 -Wait"
        break
    }

    'Install' {
        Assert-Prerequisites

        $scriptArg = if ($ScheduleMode -eq 'TwiceDaily') { "`"$ScriptPath`" --productive-only" } else { "`"$ScriptPath`"" }
        $taskAction = New-ScheduledTaskAction `
            -Execute $PythonExe `
            -Argument $scriptArg `
            -WorkingDirectory $ProjectRoot

        if ($ScheduleMode -eq 'TwiceDaily') {
            $triggerMorning = New-ScheduledTaskTrigger -Daily -At $MorningTime
            $triggerEvening = New-ScheduledTaskTrigger -Daily -At $EveningTime
            $taskTrigger = @($triggerMorning, $triggerEvening)
        } else {
            $taskTrigger = @(New-ScheduledTaskTrigger -Weekly -DaysOfWeek $DayOfWeek -At $Time)
        }

        # StartWhenAvailable matters on a laptop: if the machine was asleep at
        # 06:00 on Monday, the run happens when it next wakes rather than being
        # skipped until the following week.
        #
        # ExecutionTimeLimit of 4h stops a hung browser from holding the task
        # open indefinitely and blocking the next run via the overlap guard.
        $taskSettings = New-ScheduledTaskSettingsSet `
            -StartWhenAvailable `
            -DontStopOnIdleEnd `
            -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
            -MultipleInstances IgnoreNew `
            -RestartCount 2 `
            -RestartInterval (New-TimeSpan -Minutes 30)

        $description = @"
Career Revolution weekly job capture.
Captures published postings (text, publication date, accepting-applications
status), retires withdrawn ones, then re-scores every active user's matches.
Log: logs\weekly_capture.log
"@

        $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($existing) {
            Set-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $taskTrigger -Settings $taskSettings | Out-Null
            Write-Host "Updated existing task $TaskName." -ForegroundColor Green
        } else {
            Register-ScheduledTask `
                -TaskName $TaskName `
                -Action $taskAction `
                -Trigger $taskTrigger `
                -Settings $taskSettings `
                -Description $description `
                -RunLevel Limited | Out-Null
            Write-Host "Registered $TaskName." -ForegroundColor Green
        }

        Write-Host ""
        Write-Host "Schedule:  every $DayOfWeek at $Time"
        Write-Host "Command:   $PythonExe `"$ScriptPath`""
        Write-Host "Log:       $(Join-Path $ProjectRoot 'logs\weekly_capture.log')"
        Write-Host ""
        Show-Status
        break
    }
}
