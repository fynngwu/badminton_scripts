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

function Sync-ProjectPython([string]$Project) {
    Step 'Checking Python 3.11'

    & uv python install 3.11
    if ($LASTEXITCODE -ne 0) {
        Fail 'Python installation failed'
    }

    $python = Find-ManagedPython
    $repaired = $false

    if (-not (Test-Python $python)) {
        Step 'Python is damaged. Reinstalling...'

        & uv python install 3.11 --reinstall
        if ($LASTEXITCODE -ne 0) {
            Fail 'Python repair failed'
        }

        $python = Find-ManagedPython
        if (-not (Test-Python $python)) {
            Fail 'Python verification failed after repair'
        }

        $repaired = $true
    }

    $venv = Join-Path $Project '.venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'

    if (Test-Path -LiteralPath $venv) {
        if ($repaired -or -not (Test-Python $venvPython)) {
            Step "Removing damaged environment: $venv"
            Remove-Item -LiteralPath $venv -Recurse -Force
        }
    }

    Step "Synchronizing $Project"

    & uv sync --project $Project --python $python
    if ($LASTEXITCODE -ne 0) {
        Fail "Dependency synchronization failed: $Project"
    }

    if (-not (Test-Python $venvPython)) {
        Fail "Virtual environment verification failed: $Project"
    }

    Ok "$Project is ready"
}
