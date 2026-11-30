# Install Career Revolution Backend Autostart (Windows Startup Folder + Scheduled Task)
$ErrorActionPreference = "Stop"
$WorkDir = "C:\Users\rajeev\career_revolution"
$VbsPath = Join-Path $WorkDir "start_backend_hidden.vbs"

# 1. Place invisible launcher in user's Windows Startup folder
$StartupDir = [Environment]::GetFolderPath("Startup")
$StartupVbs = Join-Path $StartupDir "CareerRevolutionBackend.vbs"
Copy-Item -Path $VbsPath -Destination $StartupVbs -Force
Write-Host "Installed Windows Startup launcher at: $StartupVbs"

# 2. Register Scheduled Task for Logon with auto-restart settings
try {
    $Action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$VbsPath`"" -WorkingDirectory $WorkDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "CareerRevolutionBackend" -Action $Action -Trigger $Trigger -Settings $Settings -Description "Autostarts Career Revolution Backend API on port 8010" -Force | Out-Null
    Write-Host "Registered Windows Scheduled Task: CareerRevolutionBackend"
} catch {
    Write-Host "Note: Scheduled Task registration skipped (Startup folder script is active): $($_.Exception.Message)"
}

# 3. Launch immediately if not already running on port 8010
$netstat = netstat -ano | Select-String ":8010\s+.*LISTENING"
if (-not $netstat) {
    Start-Process -FilePath "wscript.exe" -ArgumentList "`"$VbsPath`"" -WorkingDirectory $WorkDir
    Write-Host "Started Career Revolution backend watchdog in background."
    Start-Sleep -Seconds 4
}
$netstatAfter = netstat -ano | Select-String ":8010\s+.*LISTENING"
if ($netstatAfter) {
    Write-Host "VERIFIED: Career Revolution backend is listening on http://localhost:8010"
} else {
    Write-Host "Waiting for backend to finish initializing on port 8010..."
}
