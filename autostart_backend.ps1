# Career Revolution Background Startup & Watchdog
# Automatically starts the backend API on port 8010 and restarts it if it crashes.
$ErrorActionPreference = "SilentlyContinue"
$WorkDir = "C:\Users\rajeev\career_revolution"
Set-Location $WorkDir

$PythonExe = Join-Path $WorkDir "venv\Scripts\python.exe"
$LogFile   = Join-Path $WorkDir "autostart_server.log"

while ($true) {
    # Check if port 8010 is already listening via netstat
    $netstat = netstat -ano | Select-String ":8010\s+.*LISTENING"
    if (-not $netstat) {
        $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Add-Content -Path $LogFile -Value "[$timestamp] Starting Career Revolution backend on port 8010..."
        & $PythonExe "run.py" *>> $LogFile
    }
    Start-Sleep -Seconds 10
}
