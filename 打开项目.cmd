@echo off
setlocal
powershell.exe -NoLogo -NoProfile -File "%~dp0scripts\open-local-project.ps1"
set "launchStatus=%errorlevel%"
if not "%launchStatus%"=="0" pause
exit /b %launchStatus%
