@echo off
rem Badminton Server + Collector launcher for Windows 10/11.
rem Double-click this file. Requires PowerShell on PATH; it installs uv when missing.
rem A local Collector on this machine is connected over ws://127.0.0.1:8766/device.
rem Press Ctrl+C to stop it. The window stays open on failure so you can read the error.
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-server.ps1" %*
set "RESULT=%ERRORLEVEL%"
popd

if "%RESULT%"=="0" exit /b 0
echo.
echo [server] Exited with code %RESULT%.
pause
exit /b %RESULT%
