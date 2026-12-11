@echo off
rem Badminton Collector launcher for Windows 10/11.
rem Double-click this file to start mitmproxy Local Capture. Windows may request administrator approval.
rem All setup lives in start-collector.ps1; the Collector then runs in this window.
rem Press Ctrl+C to stop it. The window stays open on failure so you can read the error.
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-collector.ps1" %*
set "RESULT=%ERRORLEVEL%"
popd

if "%RESULT%"=="0" exit /b 0
echo.
echo [collector] Exited with code %RESULT%.
pause
exit /b %RESULT%
