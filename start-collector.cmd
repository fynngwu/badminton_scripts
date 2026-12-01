@echo off
rem Badminton Collector one-click launcher for Windows 10/11.
rem Double-click this file. All setup logic lives in start-collector.ps1:
rem uv, Python 3.11, dependencies, collector.toml, Clash Verge Rev, the
rem mitmproxy CA and the Clash proxy rule. The Collector then runs in this
rem window and owns mitmdump; press Ctrl+C to stop it.
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

set "PS_EXE=powershell.exe"
where.exe powershell.exe >nul 2>&1 || set "PS_EXE=pwsh.exe"

"%PS_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-collector.ps1" %*
set "RESULT=%ERRORLEVEL%"
popd
if "%RESULT%"=="0" exit /b 0
echo.
echo Collector exited with code %RESULT%.
pause
exit /b %RESULT%
