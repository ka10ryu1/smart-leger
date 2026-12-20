@echo off
rem Smart Ledger backup launcher. The PowerShell implementation is kept under scripts\windows.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\backup.ps1" %*
if errorlevel 1 (
  pause
  exit /b 1
)
