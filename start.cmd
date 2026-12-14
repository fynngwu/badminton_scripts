@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File ".\start-collector.ps1" -Tray %*
set "RESULT=%ERRORLEVEL%"
popd
if "%RESULT%"=="0" exit /b 0
echo [launcher] Startup failed. See logs\launcher.log.
pause
exit /b %RESULT%
