# Badminton Server 一键启动（Windows 10/11），由 start.cmd 调用。
# 主流程：ensure_uv → sync_dependencies → start_server
# 每一步都按实际状态判断，重复运行不会重复安装或改写 PATH。
# 主服务初始化 uv 后启动独立窗口中的采集端。
#
# 参数：全部原样传给 server.app（例如 -Port 8000）。

[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Arguments = @()
)

$ErrorActionPreference = 'Stop'

$Root        = Split-Path -Parent $MyInvocation.MyCommand.Path
$UvDirectory = Join-Path $env:USERPROFILE '.local\bin'

Set-Location -LiteralPath $Root
$env:UV_PROJECT_ENVIRONMENT = Join-Path $Root '.venv-server'

function Step($message) { Write-Host "[server] $message" -ForegroundColor Cyan }
function Ok($message)   { Write-Host "[ OK ] $message" -ForegroundColor Green }
function Fail($message) { Write-Host "[FAIL] $message" -ForegroundColor Red; exit 1 }

# ── 1. uv ───────────────────────────────────────────────────────────────
# 与 start-collector.ps1 共用 %USERPROFILE%\.local\bin：两个程序使用同一份 uv，
# 用户级的 uv Python 与缓存也只下载一次。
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
        Step '未检测到 uv，使用 Astral 官方安装器安装到 %USERPROFILE%\.local\bin'
        $env:UV_INSTALL_DIR = $UvDirectory
        $env:UV_NO_MODIFY_PATH = '1'
        try { Invoke-RestMethod 'https://astral.sh/uv/install.ps1' | Invoke-Expression }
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

# ── 2. Python 与项目依赖 ────────────────────────────────────────────────
# 主服务使用独立的 .venv-server，与采集端共享 uv 下载缓存。
function Sync-Dependencies {
    Step '确保 Python 3.11 可用'
    & uv python install 3.11
    if ($LASTEXITCODE -ne 0) { Fail 'uv python install 3.11 失败，请检查网络连接' }
    Step '同步 badminton-server 依赖'
    & uv sync --package badminton-server --python 3.11
    if ($LASTEXITCODE -ne 0) { Fail 'uv sync 失败，请检查上方 uv 输出' }
    Ok '依赖已同步'
}

# ── 3. 启动主服务 ───────────────────────────────────────────────────────
# 页面直接使用仓库中已提交的 web_dist，不需要安装 Node.js。
function Start-Server {
    Write-Host ''
    Write-Host '启动主服务，请保持本窗口打开（Ctrl+C 结束）。' -ForegroundColor Green
    Write-Host ''
    & uv run --no-sync --package badminton-server -- python -m server.app --data-dir . --config-template apps/server/config.example.toml @Arguments
    exit $LASTEXITCODE
}

# ── main ────────────────────────────────────────────────────────────────
Write-Host ''
Write-Host '========== Badminton Server ==========' -ForegroundColor DarkCyan

Ensure-Uv
Sync-Dependencies
Start-Process -FilePath $env:ComSpec -WorkingDirectory $Root -ArgumentList '/d', '/c', 'call start-collector.cmd'
Start-Server
