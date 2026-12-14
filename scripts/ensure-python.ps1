# Shared Python initialization for Windows launchers.

Remove-Item Env:VIRTUAL_ENV, Env:PYTHONHOME, Env:PYTHONPATH, Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue

$UvDirectory = Join-Path $env:USERPROFILE '.local\bin'
function Step($message) { Write-Host "[setup] $message" -ForegroundColor Cyan }
function Ok($message)   { Write-Host "[ OK ] $message" -ForegroundColor Green }
function Fail($message) { throw $message }

function Add-PathDirectory([string]$Directory) {
    # 用户级 PATH 持久化，保留已有内容且不重复添加。
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $entries = @($userPath -split ';' | Where-Object { $_ })
    if ($entries -notcontains $Directory) {
        $newPath = (($entries + $Directory) -join ';')
        [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
        Ok "已把 $Directory 加入用户 PATH"
    }
    # 当前进程 PATH 立即生效，保证本脚本可以执行 uv。
    $processEntries = @($env:Path -split ';' | Where-Object { $_ })
    if ($processEntries -notcontains $Directory) {
        $env:Path = (($processEntries + $Directory) -join ';')
    }
}

function Ensure-Uv {
    $uvExe = Join-Path $UvDirectory 'uv.exe'
    if (-not (Get-Command uv.exe -ErrorAction SilentlyContinue) -and -not (Test-Path -LiteralPath $uvExe)) {
        Step '未检测到 uv，优先通过中科大镜像安装到 %USERPROFILE%\.local\bin'
        $env:UV_INSTALL_DIR = $UvDirectory
        $env:UV_NO_MODIFY_PATH = '1'
        try { Install-Uv }
        catch { Fail "uv 安装失败：$($_.Exception.Message)" }
        finally {
            Remove-Item Env:\UV_INSTALL_DIR, Env:\UV_NO_MODIFY_PATH -ErrorAction SilentlyContinue
        }
        if (-not (Test-Path -LiteralPath $uvExe)) { Fail "uv 安装完成，但未找到 $uvExe" }
    }
    # 官方安装器的 PATH 配置并不总生效，这里主动维护。
    Add-PathDirectory $UvDirectory
    $version = & uv --version
    if ($LASTEXITCODE -ne 0) { Fail 'uv 无法执行，请检查 PATH 与安装结果' }
    Ok "uv 可用：$version"
}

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
