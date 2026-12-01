@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1

set "UV_EXE=uv.exe"
where.exe uv.exe >nul 2>&1
if not errorlevel 1 goto run

set "UV_EXE=%CD%\.uv\uv.exe"
if exist "%UV_EXE%" goto run
set "UV_UNMANAGED_INSTALL=%CD%\.uv"
powershell.exe -NoProfile -Command "$ErrorActionPreference = 'Stop'; Invoke-RestMethod 'https://astral.sh/uv/install.ps1' | Invoke-Expression"
if errorlevel 1 goto install_failed
if not exist "%UV_EXE%" goto install_failed
set "UV_UNMANAGED_INSTALL="

:run
"%UV_EXE%" run --package badminton-server -- python -m server.app --data-dir . --config-template apps/server/config.example.toml %*
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%

:install_failed
echo Could not install uv. 1>&2
popd
exit /b 1
