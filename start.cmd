@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
start "" "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0start-server.ps1" %*
popd
