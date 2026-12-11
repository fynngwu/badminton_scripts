# Badminton Collector 一键启动（Windows 10/11），由 start-collector.cmd 调用。
# 主流程：准备依赖、释放采集端端口、信任 mitmproxy CA、启动 Collector。

[CmdletBinding()]
param(
    [switch]$Elevated
)

$ErrorActionPreference = 'Stop'

$Root        = Split-Path -Parent $MyInvocation.MyCommand.Path
$UvDirectory = Join-Path $env:USERPROFILE '.local\bin'
$CaFile      = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'

# 凭证接收与设备通道端口，与 Collector 默认值一致。
$InboxPort  = 8765
$DevicePort = 8766
$CollectorPorts = @($InboxPort, $DevicePort)

Set-Location -LiteralPath $Root

function Step($message) { Write-Host "[collector] $message" -ForegroundColor Cyan }
function Ok($message)   { Write-Host "[ OK ] $message" -ForegroundColor Green }
function Fail($message) { Write-Host "[FAIL] $message" -ForegroundColor Red; exit 1 }

function Test-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# ── 1. uv ───────────────────────────────────────────────────────────────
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
. (Join-Path $Root 'scripts\ensure-python.ps1')

function Sync-Dependencies {
    Sync-ProjectPython 'apps/collector'
}

# ── 3. 端口 ─────────────────────────────────────────────────────────────
# 8765、8766 是采集端的固定工作端口，启动前释放。
function Test-PortListening([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Release-Ports {
    # PID → 它监听的采集端端口，用于结束前逐条记录并去重。
    $owners = @{}
    foreach ($port in $CollectorPorts) {
        foreach ($listener in @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
            $processId = $listener.OwningProcess
            if (-not $processId) { continue }
            if ($processId -eq $PID) { Fail "端口 $port 被启动脚本自身 (PID $PID) 占用，请先停止占用该端口的程序" }
            if (-not $owners.ContainsKey($processId)) { $owners[$processId] = @() }
            if ($owners[$processId] -notcontains $port) { $owners[$processId] += $port }
        }
    }
    foreach ($processId in $owners.Keys) {
        $ports = $owners[$processId] -join ', '
        $name = (Get-CimInstance Win32_Process -Filter "ProcessId = $processId" -ErrorAction SilentlyContinue).Name
        if (-not $name) { $name = 'unknown' }
        Step "结束占用端口 $ports 的进程：$name (PID $processId)"
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
        Wait-Process -Id $processId -Timeout 10 -ErrorAction SilentlyContinue
    }
    $busy = @($CollectorPorts | Where-Object { Test-PortListening $_ })
    if ($busy.Count -gt 0) { Fail "端口清理失败，仍被占用：$($busy -join ', ')" }
    Ok "端口已就绪：$($CollectorPorts -join ', ')"
}

# ── 4. mitmproxy CA ─────────────────────────────────────────────────────
function Get-Thumbprint([string]$CertFile) {
    try { return (Get-PfxCertificate -FilePath $CertFile).Thumbprint.ToUpper() }
    catch { return $null }
}

function Test-Trusted([string]$Thumbprint) {
    if (-not $Thumbprint) { return $false }
    foreach ($store in @('LocalMachine', 'CurrentUser')) {
        $found = Get-ChildItem -Path "Cert:\$store\Root" -ErrorAction SilentlyContinue |
            Where-Object { $_.Thumbprint.ToUpper() -eq $Thumbprint }
        if ($found) { return $true }
    }
    return $false
}

# 无头启动一个 mitmdump，让它按官方机制创建 ~/.mitmproxy 下的 CA，随后立即结束。
# 生成 CA 时禁用代理服务，无需绑定本地端口。
function New-Certificate {
    $mitmdump = Join-Path $Root 'apps\collector\.venv\Scripts\mitmdump.exe'
    if (-not (Test-Path -LiteralPath $mitmdump)) { Fail "未找到 $mitmdump；请先同步项目依赖" }
    Step '生成 mitmproxy CA（仅首次运行，约 10 秒）'
    $process = Start-Process -FilePath $mitmdump -PassThru -NoNewWindow -ArgumentList @(
        '-q', '--set', 'server=false')
    try {
        $deadline = (Get-Date).AddSeconds(45)
        while ((Get-Date) -lt $deadline -and -not $process.HasExited -and -not (Test-Path -LiteralPath $CaFile)) {
            Start-Sleep -Milliseconds 300
        }
    } finally {
        # 无论证书是否生成，临时 mitmdump 都必须退出。
        if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue }
        $process.WaitForExit(10000) | Out-Null
    }
    if (-not (Test-Path -LiteralPath $CaFile)) { Fail "mitmproxy 未能生成 CA：$CaFile" }
    Ok "mitmproxy CA 已生成：$CaFile"
}

function Install-Certificate([string]$CertFile, [string]$Thumbprint) {
    if (-not (Test-Admin)) {
        $exe = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh' } else { 'powershell.exe' }
        $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Elevated')
        Step '需要管理员权限把 mitmproxy CA 写入 LocalMachine\Root，正在请求提权'
        Write-Host '[INFO] 提权窗口会继续同一套流程，采集端也运行在那里；本窗口可以关闭' -ForegroundColor Gray
        try {
            $process = Start-Process -FilePath $exe -Verb RunAs -PassThru -ArgumentList ($arguments -join ' ')
        } catch { Fail "未获得管理员权限：$($_.Exception.Message)。未做任何修改" }
        exit $process.ExitCode
    }
    Step "把 mitmproxy CA 写入 LocalMachine\Root：$CertFile"
    & certutil.exe -addstore Root $CertFile | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Trusted $Thumbprint)) { Fail 'CA 安装或指纹校验失败' }
    Ok 'mitmproxy CA 已受信任'
}

function Ensure-Certificate {
    if (-not (Test-Path -LiteralPath $CaFile)) { New-Certificate }
    $thumbprint = Get-Thumbprint $CaFile
    if (-not $thumbprint) { Fail "无法读取 CA 指纹：$CaFile" }
    if (Test-Trusted $thumbprint) { Ok 'mitmproxy CA 已受信任'; return }

    # 首次信任前明确说明用途并取得授权；已授权（提权重入）时不再重复询问。
    if (-not $Elevated) {
        Write-Host ''
        Write-Host '[INFO] 采集端需要在本机解密预约请求，才能拿到登录 Token。同意后将：' -ForegroundColor Gray
        Write-Host '[INFO]   · 把该 mitmproxy CA 加入本机受信任的根证书 LocalMachine\Root（需要管理员）' -ForegroundColor Gray
        Write-Host '[INFO]   · 弹出一次 Windows 管理员授权，在新窗口继续剩余步骤' -ForegroundColor Gray
        Write-Host "[INFO]   CA 文件：$CaFile" -ForegroundColor Gray
        Write-Host "[INFO]   指纹    ：$thumbprint" -ForegroundColor Gray
        Write-Host '[INFO] 该证书只用于本机代理解密；不需要时可在根证书中按指纹删除。' -ForegroundColor Gray
        $answer = Read-Host '是否信任该 mitmproxy CA？输入 y 继续，其它取消'
        if ($answer -notin @('y', 'Y', 'yes')) { Fail '未获授权，已取消，未做任何修改' }
    }
    Install-Certificate $CaFile $thumbprint
}

# ── 5. 启动采集端 ───────────────────────────────────────────────────────
# 启动命令集中在这里，便于随 Collector 重构统一调整。
function Start-Collector {
    Write-Host ''
    Write-Host '启动采集端，请保持本窗口打开（Ctrl+C 结束）。' -ForegroundColor Green
    Write-Host ''
    & uv run --no-sync --project apps/collector -- python -m collector.app
    exit $LASTEXITCODE
}

# ── main ────────────────────────────────────────────────────────────────
Write-Host ''
Write-Host '========== Badminton Collector ==========' -ForegroundColor DarkCyan

Ensure-Uv
Release-Ports
Sync-Dependencies
Ensure-Certificate
Start-Collector
