$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
Remove-Item Env:VIRTUAL_ENV, Env:PYTHONHOME, Env:PYTHONPATH, Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
$bin = Join-Path $env:USERPROFILE '.local\bin'
$env:Path = "$bin;$env:Path"

function Invoke-Tool($exe) {
    & $exe @args
    if ($LASTEXITCODE) { throw "$exe 退出码 $LASTEXITCODE" }
}

function Ensure-Python {
    Write-Host '检查 uv 和 Python 3.11...'
    if (-not (Get-Command uv.exe -ErrorAction SilentlyContinue)) {
        $env:UV_INSTALL_DIR = $bin
        $env:UV_NO_MODIFY_PATH = '1'
        $mirror = 'https://mirrors.ustc.edu.cn/github-release/astral-sh/uv/LatestRelease/'
        $env:UV_DOWNLOAD_URL = $mirror
        try { Invoke-Tool "$PSHOME\powershell.exe" -NoProfile -Command "irm '${mirror}uv-installer.ps1' -TimeoutSec 20 -ErrorAction Stop | iex" | Out-Host }
        catch {
            $env:UV_DOWNLOAD_URL = $null
            Invoke-Tool "$PSHOME\powershell.exe" -NoProfile -Command 'irm https://astral.sh/uv/install.ps1 -TimeoutSec 20 -ErrorAction Stop | iex' | Out-Host
        }
    }
    $find = 'python','find','--system','--managed-python','--no-project','3.11'
    try {
        $python = Invoke-Tool uv.exe @find
        Invoke-Tool $python -I -c 'import re,json,ssl,sqlite3,asyncio,sys; assert sys.version_info[:2]==(3,11)' | Out-Host
    } catch {
        try { Invoke-Tool uv.exe python install 3.11 --reinstall --mirror https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/ | Out-Host }
        catch { Invoke-Tool uv.exe python install 3.11 --reinstall | Out-Host }
        $python = Invoke-Tool uv.exe @find
    }
    return $python
}

function Sync-ProjectPython($project) {
    Write-Host "同步依赖 $project..."
    $venv = Join-Path $project '.venv'
    if (Test-Path -LiteralPath $venv) {
        try { Invoke-Tool "$venv\Scripts\python.exe" -I -c 'import ssl,sqlite3,asyncio' }
        catch { Remove-Item -LiteralPath $venv -Recurse -Force }
    }
    $sync = 'sync','--inexact','--project',$project,'--python',$python
    try { Invoke-Tool uv.exe @sync --default-index https://pypi.tuna.tsinghua.edu.cn/simple }
    catch { Invoke-Tool uv.exe @sync --default-index https://pypi.org/simple }
}
