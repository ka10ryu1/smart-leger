@echo off
rem Smart Ledger restore launcher. The PowerShell implementation is kept under scripts\windows.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\restore.ps1" %*
rem The PowerShell script waits for Enter itself (unless -NoPause), so pass its exit code through without pausing again.
exit /b %errorlevel%
