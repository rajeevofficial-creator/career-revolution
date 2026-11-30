' Invisible Windows Startup Launcher for Career Revolution Backend
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\rajeev\career_revolution"
WshShell.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""C:\Users\rajeev\career_revolution\autostart_backend.ps1""", 0, False
