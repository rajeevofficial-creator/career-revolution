<#
.SYNOPSIS
    Register, inspect or remove the source-validation scheduled task.

.DESCRIPTION
    Companion to register_weekly_capture.ps1, on a deliberately slower cadence.

    The two jobs answer different questions and decay on different timescales:

      weekly_capture     "what is published?"      job postings turn over weekly
      validate_sources   "are our sources real?"   a careers URL changes maybe
                                                   once a year - and when it does,
                                                   the source silently produces
                                                   nothing while still claiming
                                                   to be qualified

    Running validation weekly would add 200+ outbound requests per week to sites
    we would rather not annoy, to detect something that changes annually. Every
    four weeks is the right trade.

    Idempotent - re-running updates the existing task instead of duplicating it.

.PARAMETER Action
    Install (default), Status, Remove, or RunNow.

.PARAMETER DayOfWeek
    Day to run. Default Sunday - quiet for the sites being probed, and it lands
    before Monday's capture so the capture crawls a freshly-labelled registry.

.PARAMETER Time
    24h start time, default 05:00 (an hour before the weekly capture).

.PARAMETER Country
    Optional country filter, matched against the registry. Omit to validate all
    countries - which is what you want once the UAE or any other market is added.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1
    powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Action Status
    powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Action RunNow
    powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Country UAE
    powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Action Remove
#>

[CmdletBinding()]
param(
    [ValidateSet('Install', 'Status', 'Remove', 'RunNow')]
    [string]$Action = 'Install',

    [ValidateSet('Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday')]
    [string]$DayOfWeek = 'Sunday',

    [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')]
    [string]$Time = '05:00',

    [string]$Country = ''
)

$ErrorActionPreference = 'Stop'
$TaskName = 'CareerRevolution-SourceValidation'

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PythonExe   = Join-Path $ProjectRoot 'venv\Scripts\python.exe'
$ScriptPath  = Join-Path $ProjectRoot 'scripts\validate_sources.py'

function Assert-Prerequisites {
    if (-not (Test-Path $PythonExe)) {
        throw "Virtualenv Python not found at $PythonExe. Create the venv first."
    }
    if (-not (Test-Path $ScriptPath)) {
        throw "Validation script not found at $ScriptPath."
    }
}

function Show-Status {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Host "Not installed." -ForegroundColor Yellow
        Write-Host "  Install with: powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1"
        return
    }

    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    Write-Host "Task:        $TaskName" -ForegroundColor Green
    Write-Host "State:       $($task.State)"
    Write-Host "Last run:    $($info.LastRunTime)"
    Write-Host "Next run:    $($info.NextRunTime)"

    $code = $info.LastTaskResult
    $meaning = switch ($code) {
        0       { 'completed' }
        1       { 'FAILED - see logs\validate_sources.log' }
        2       { 'skipped - another validation run was already in flight' }
        3       { 'misconfigured - no active sources for the requested country' }
        267011  { 'has not run yet' }
        default { "unrecognised code $code" }
    }
    Write-Host "Last result: $code  ($meaning)"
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
        Write-Host "Follow it with:"
        Write-Host "  Get-Content logs\validate_sources.log -Tail 20 -Wait"
        break
    }

    'Install' {
        Assert-Prerequisites

        $argLine = "`"$ScriptPath`""
        if ($Country) { $argLine += " --country `"$Country`"" }

        $taskAction = New-ScheduledTaskAction `
            -Execute $PythonExe `
            -Argument $argLine `
            -WorkingDirectory $ProjectRoot

        # Every 4 weeks. PowerShell's New-ScheduledTaskTrigger has no native
        # monthly option, and -WeeksInterval 4 is both supported and better
        # aligned with the weekly capture than a calendar month would be.
        $taskTrigger = New-ScheduledTaskTrigger `
            -Weekly -WeeksInterval 4 -DaysOfWeek $DayOfWeek -At $Time

        # StartWhenAvailable matters on a laptop: a machine asleep at 05:00 on a
        # Sunday should catch up on the next wake rather than skip a whole month.
        $taskSettings = New-ScheduledTaskSettingsSet `
            -StartWhenAvailable `
            -DontStopOnIdleEnd `
            -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
            -MultipleInstances IgnoreNew `
            -RestartCount 1 `
            -RestartInterval (New-TimeSpan -Minutes 30)

        $description = @"
Career Revolution source validation (every 4 weeks).
Checks each active job source for reachability and recent yield, then sets
maturity_level from demonstrated output rather than appearance.
Log: logs\validate_sources.log
"@

        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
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
        Write-Host "Schedule:  every 4 weeks on $DayOfWeek at $Time"
        if ($Country) { Write-Host "Scope:     $Country" } else { Write-Host "Scope:     all countries" }
        Write-Host "Command:   $PythonExe $argLine"
        Write-Host "Log:       $(Join-Path $ProjectRoot 'logs\validate_sources.log')"
        Write-Host ""
        Show-Status
        break
    }
}
