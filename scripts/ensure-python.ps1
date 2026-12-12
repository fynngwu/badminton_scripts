# Shared Python initialization for Windows launchers.

Remove-Item Env:VIRTUAL_ENV, Env:PYTHONHOME, Env:PYTHONPATH, Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue

function Test-Python([string]$Executable) {
    if (-not $Executable -or -not (Test-Path -LiteralPath $Executable)) {
        return $false
    }

    & $Executable -I -c "import re, json, ssl, sqlite3, asyncio, sys; assert sys.version_info[:2] == (3, 11)"
    return ($LASTEXITCODE -eq 0)
}

function Find-ManagedPython {
    $path = & uv python find --system --managed-python --no-project 3.11
    if ($LASTEXITCODE -eq 0) {
        return ([string]$path).Trim()
    }
    return ''
}

function Install-Uv {
    $mirror = 'https://mirrors.ustc.edu.cn/github-release/astral-sh/uv/LatestRelease/'
    $powershell = Join-Path $PSHOME 'powershell.exe'
    & $powershell -NoProfile -Command "`$env:UV_DOWNLOAD_URL = '$mirror'; irm '${mirror}uv-installer.ps1' -TimeoutSec 20 -ErrorAction Stop | iex"
    if ($LASTEXITCODE -ne 0) {
        & $powershell -NoProfile -Command "`$env:UV_DOWNLOAD_URL = `$null; irm 'https://astral.sh/uv/install.ps1' -TimeoutSec 20 -ErrorAction Stop | iex"
    }
    if ($LASTEXITCODE -ne 0) { throw 'uv installer failed' }
}

function Sync-ProjectPython([string]$Project) {
    Step 'Checking Python 3.11'

    $python = Find-ManagedPython
    if (-not (Test-Python $python)) {
        Step 'Installing or repairing Python 3.11'
        & uv python install 3.11 --reinstall --mirror 'https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/'
        if ($LASTEXITCODE -ne 0) {
            & uv python install 3.11 --reinstall --mirror 'https://github.com/astral-sh/python-build-standalone/releases/download'
        }
        if ($LASTEXITCODE -ne 0) {
            Fail 'Python installation or repair failed'
        }

        $python = Find-ManagedPython
        if (-not (Test-Python $python)) {
            Fail 'Python verification failed'
        }
    }

    $venv = Join-Path $Project '.venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'

    if (Test-Path -LiteralPath $venv) {
        if (-not (Test-Python $venvPython)) {
            Step "Removing damaged environment: $venv"
            Remove-Item -LiteralPath $venv -Recurse -Force
        }
    }

    Step "Synchronizing $Project"

    & uv sync --inexact --project $Project --python $python --default-index 'https://pypi.tuna.tsinghua.edu.cn/simple'
    if ($LASTEXITCODE -ne 0) {
        & uv sync --inexact --project $Project --python $python --default-index 'https://pypi.org/simple'
    }
    if ($LASTEXITCODE -ne 0) {
        Fail "Dependency synchronization failed: $Project"
    }

    if (-not (Test-Python $venvPython)) {
        Fail "Virtual environment verification failed: $Project"
    }

    Ok "$Project is ready"
}
