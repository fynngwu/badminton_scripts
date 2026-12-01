# Badminton Collector 一键启动（Windows 10/11），由 start-collector.cmd 调用。
# 前置条件：已自行安装并配置好 Clash Verge Rev。
# 主流程：require_clash → ensure_uv → sync_dependencies → release_ports
#         → ensure_certificate → configure_clash → start_collector
# 每一步都按实际状态判断，重复运行不会重复安装或改写配置。
#
# 参数：-RestoreClash 恢复首次运行前的 Clash 全局扩展脚本后退出。

[CmdletBinding()]
param(
    [switch]$RestoreClash,
    [switch]$Elevated
)

$ErrorActionPreference = 'Stop'

$Root        = Split-Path -Parent $MyInvocation.MyCommand.Path
$UvDirectory = Join-Path $env:USERPROFILE '.local\bin'
$CaFile      = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'
$ClashState  = Join-Path $Root '.setup-state\clash'
$ClashBackup = Join-Path $ClashState 'Script.js.original'
$ClashAbsent = Join-Path $ClashState 'Script.js.original_absent.flag'
$ClashPath   = Join-Path $ClashState 'script_path.txt'
$SiteFile    = Join-Path $Root 'packages\protocol\src\protocol\messages.py'
$ClashFolder = 'io.github.clash-verge-rev.clash-verge-rev'
$ProxyName   = 'MITM-Reservation'
$BlockBegin  = '// BADMINTON_SETUP_BEGIN'
$BlockEnd    = '// BADMINTON_SETUP_END'

# 采集端监听的三个端口；与 Collector 重构后的默认值保持一致。
$MitmPort   = 8080
$InboxPort  = 8765
$DevicePort = 8766
$CollectorPorts = @($MitmPort, $InboxPort, $DevicePort)

Set-Location -LiteralPath $Root

function Step($message) { Write-Host "[collector] $message" -ForegroundColor Cyan }
function Ok($message)   { Write-Host "[ OK ] $message" -ForegroundColor Green }
function Fail($message) { Write-Host "[FAIL] $message" -ForegroundColor Red; exit 1 }

function Test-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# ── 1. Clash Verge Rev 前置检查 ─────────────────────────────────────────
function Find-ClashExe {
    foreach ($process in @(Get-Process -Name 'clash-verge' -ErrorAction SilentlyContinue)) {
        try { if ($process.Path -and (Test-Path -LiteralPath $process.Path)) { return $process.Path } } catch { }
    }
    $directories = @()
    foreach ($key in @(
            'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge',
            'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge',
            'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge')) {
        $item = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
        if ($item.InstallLocation) {
            $directories += [Environment]::ExpandEnvironmentVariables(([string]$item.InstallLocation).Trim('"'))
        }
    }
    $directories += @((Join-Path $env:ProgramFiles 'Clash Verge'),
        (Join-Path ${env:ProgramFiles(x86)} 'Clash Verge'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Clash Verge'))
    foreach ($directory in $directories) {
        if (-not $directory) { continue }
        foreach ($name in @('clash-verge.exe', 'Clash Verge.exe')) {
            $exe = Join-Path $directory $name
            if (Test-Path -LiteralPath $exe) { return $exe }
        }
    }
    return $null
}

# 配置根目录：优先环境变量覆盖，其次是启动过之后实际存在的那一个。
function Find-ClashRoot {
    $candidates = @()
    if ($env:CLASH_VERGE_CONFIG_DIR) { $candidates += $env:CLASH_VERGE_CONFIG_DIR }
    $candidates += @((Join-Path $env:APPDATA $ClashFolder), (Join-Path $env:LOCALAPPDATA $ClashFolder))
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath (Join-Path $candidate 'profiles')) { return $candidate }
    }
    return $candidates[0]
}

function Require-Clash {
    if (Find-ClashExe) { Ok 'Clash Verge Rev 已安装'; return }
    if (Test-Path -LiteralPath (Join-Path (Find-ClashRoot) 'profiles')) {
        Ok 'Clash Verge Rev 已安装'; return
    }
    Fail '未检测到 Clash Verge Rev。请先安装并配置好 Clash Verge Rev（全局扩展脚本由本脚本注入）后重试'
}

# 预约域名与采集端 mitm 过滤同源：都来自 protocol.ReservationSite.host，避免两处漂移。
function Read-ReservationHost {
    $match = [regex]::Match((Get-Content -LiteralPath $SiteFile -Raw -Encoding UTF8),
        '(?m)^\s*host\s*=\s*"([^"]+)"')
    if (-not $match.Success) { Fail "无法从 $SiteFile 读取 ReservationSite.host" }
    return $match.Groups[1].Value
}

# ── 2. uv ───────────────────────────────────────────────────────────────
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

# ── 3. Python 与项目依赖 ────────────────────────────────────────────────
function Sync-Dependencies {
    Step '确保 Python 3.11 可用'
    & uv python install 3.11
    if ($LASTEXITCODE -ne 0) { Fail 'uv python install 3.11 失败，请检查网络连接' }
    Step '同步 badminton-collector 依赖'
    & uv sync --package badminton-collector
    if ($LASTEXITCODE -ne 0) { Fail 'uv sync 失败，请检查上方 uv 输出' }
    Ok '依赖已同步'
}

# ── 4. 端口 ─────────────────────────────────────────────────────────────
# 只有路径或命令行属于本项目的进程才会被结束，其它占用者直接报错退出。
function Test-ProjectProcess($process) {
    $exe = ([string]$process.ExecutablePath).ToLowerInvariant()
    $command = ([string]$process.CommandLine).ToLowerInvariant()
    $root = $Root.ToLowerInvariant()
    if ($exe -and ($exe.StartsWith("$root\.venv\") -or $exe.StartsWith("$root\.uv\"))) { return $true }
    return ($command -and $command.Contains($root))
}

function Test-PortListening([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Release-Ports {
    foreach ($port in $CollectorPorts) {
        $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
        foreach ($listener in $listeners) {
            $processId = $listener.OwningProcess
            if (-not $processId -or $processId -eq $PID) { continue }
            $process = Get-CimInstance Win32_Process -Filter "ProcessId = $processId" -ErrorAction SilentlyContinue
            $name = if ($process) { $process.Name } else { 'unknown' }
            if (-not $process -or -not (Test-ProjectProcess $process)) {
                Fail "端口 $port 被 $name (PID $processId) 占用，且不属于本项目。请先关闭该程序后重试"
            }
            Step "端口 $port 被本项目旧进程占用：$name (PID $processId)，正在结束"
            Stop-Process -Id $processId -Force
            Wait-Process -Id $processId -Timeout 10 -ErrorAction SilentlyContinue
        }
    }
    $busy = @($CollectorPorts | Where-Object { Test-PortListening $_ })
    if ($busy.Count -gt 0) { Fail "端口清理失败，仍被占用：$($busy -join ', ')" }
    Ok "端口已就绪：$($CollectorPorts -join ', ')"
}

# ── 5. mitmproxy CA ─────────────────────────────────────────────────────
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
# listen-port 0 由系统分配空闲端口，不占用采集端要用的 8080。
function New-Certificate {
    $mitmdump = Join-Path $Root '.venv\Scripts\mitmdump.exe'
    if (-not (Test-Path -LiteralPath $mitmdump)) { Fail "未找到 $mitmdump；请先同步项目依赖" }
    Step '生成 mitmproxy CA（仅首次运行，约 10 秒）'
    $process = Start-Process -FilePath $mitmdump -PassThru -NoNewWindow -ArgumentList @(
        '-q', '--listen-host', '127.0.0.1', '--listen-port', '0')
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

# ── 6. Clash 全局扩展脚本 ───────────────────────────────────────────────
function Get-ScriptPath([string]$ConfigRoot) { return (Join-Path $ConfigRoot 'profiles\Script.js') }

# 只在第一次接管时备份原始脚本；重复运行绝不覆盖备份。
function Backup-Script([string]$Target) {
    if ((Test-Path -LiteralPath $ClashBackup) -or (Test-Path -LiteralPath $ClashAbsent)) { return }
    New-Item -ItemType Directory -Path $ClashState -Force | Out-Null
    if (Test-Path -LiteralPath $Target) {
        Copy-Item -LiteralPath $Target -Destination $ClashBackup -Force
        Ok "已备份 Clash 原始全局扩展脚本：$ClashBackup"
    } else {
        Set-Content -LiteralPath $ClashAbsent -Value '1' -Encoding ASCII
        Ok 'Clash 原本没有 Script.js，已记录原始状态'
    }
}

# 在现有脚本上注入预约规则段并返回新内容；无法识别格式时返回 $null。
function Add-ReservationRule([string]$Text, [string]$ReservationHost, [int]$Port) {
    $block = @"
$BlockBegin
  // 由 badminton_scripts/start-collector.ps1 注入：把预约域名的请求转发给本机 mitmdump。
  // 本段按标记块整体更新；撤销方式：start-collector.cmd -RestoreClash
  const __badmintonProxyName = "$ProxyName";
  const __badmintonRule = "DOMAIN,$ReservationHost,$ProxyName";

  config.proxies = Array.isArray(config.proxies) ? config.proxies : [];
  config.proxies = config.proxies.filter(
    p => !(p && p.name === __badmintonProxyName)
  );
  config.proxies.push({
    name: __badmintonProxyName,
    type: "http",
    server: "127.0.0.1",
    port: $Port,
  });

  config.rules = Array.isArray(config.rules) ? config.rules : [];
  config.rules = config.rules.filter(r => r !== __badmintonRule);
  config.rules.unshift(__badmintonRule);
$BlockEnd
"@
    if ($Text.Contains($BlockBegin)) {
        $pattern = [regex]::Escape($BlockBegin) + '(?s).*?' + [regex]::Escape($BlockEnd)
        return [regex]::Replace($Text, $pattern, { param($match) $block })
    }
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return "function main(config, profileName) {`r`n$block`r`n  return config;`r`n}`r`n"
    }
    if ([regex]::IsMatch($Text, 'function\s+main\s*\(')) {
        # 原脚本可能在自己逻辑里改写 rules/proxies：重命名原 main 再包一层，
        # 让原逻辑先执行、预约规则最后追加，保证规则不会被覆盖。
        $renamed = [regex]::Replace($Text, 'function\s+main\s*\(', 'function __badminton_original_main(', 1)
        $wrapper = "`r`n`r`nfunction main(config, profileName) {`r`n" +
            "  config = __badminton_original_main(config, profileName) || config;`r`n" +
            "$block`r`n  return config;`r`n}`r`n"
        return $renamed + $wrapper
    }
    return $null
}

function Restart-Clash {
    $exe = Find-ClashExe
    $processes = @(Get-Process -Name 'clash-verge' -ErrorAction SilentlyContinue)
    if (-not $exe -and $processes.Count -eq 0) {
        Write-Host '[WARN] 未运行 Clash Verge 且找不到可执行文件：请手动启动 Clash Verge 使脚本生效' -ForegroundColor Yellow
        return
    }
    if ($processes.Count -eq 0) {
        Start-Process -FilePath $exe | Out-Null
        Ok 'Clash Verge 已启动'
        return
    }
    if (-not $exe) {
        Write-Host '[WARN] 无法取得 Clash Verge 路径：请手动重启 Clash Verge 使脚本生效' -ForegroundColor Yellow
        return
    }
    Step '重启 Clash Verge 使全局扩展脚本生效'
    $processes | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    Start-Process -FilePath $exe | Out-Null
    Ok 'Clash Verge 已重启'
}

function Configure-Clash {
    $scriptPath = Get-ScriptPath (Find-ClashRoot)
    $original = ''
    if (Test-Path -LiteralPath $scriptPath) {
        $original = Get-Content -LiteralPath $scriptPath -Raw -Encoding UTF8
    }
    $updated = Add-ReservationRule $original (Read-ReservationHost) $MitmPort
    if ($null -eq $updated) {
        Fail "无法识别 Clash 全局扩展脚本格式（缺少 function main）：$scriptPath。请手动处理后重试"
    }

    if ($updated -ne $original) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $scriptPath) -Force | Out-Null
        Backup-Script $scriptPath
        Set-Content -LiteralPath $ClashPath -Value $scriptPath -Encoding UTF8
        [IO.File]::WriteAllText($scriptPath, $updated, (New-Object System.Text.UTF8Encoding($false)))
        Ok "已注入预约规则：$scriptPath"
        Restart-Clash
        return
    }
    Ok '预约规则已是最新'
    if (-not (Get-Process -Name 'clash-verge' -ErrorAction SilentlyContinue)) { Restart-Clash }
}

# ── 7. 恢复 Clash 原始脚本 ──────────────────────────────────────────────
function Restore-ClashScript {
    $scriptPath = Get-ScriptPath (Find-ClashRoot)
    if (Test-Path -LiteralPath $ClashPath) {
        $recorded = (Get-Content -LiteralPath $ClashPath -Raw -Encoding UTF8).Trim()
        if ($recorded) { $scriptPath = $recorded }
    }
    if (Test-Path -LiteralPath $ClashBackup) {
        Copy-Item -LiteralPath $ClashBackup -Destination $scriptPath -Force
        Ok "已恢复首次运行前的 Clash 全局扩展脚本：$scriptPath"
    } elseif (Test-Path -LiteralPath $ClashAbsent) {
        Remove-Item -LiteralPath $scriptPath -Force -ErrorAction SilentlyContinue
        Ok '首次运行前没有 Script.js，已删除本脚本创建的全局扩展脚本'
    } else {
        Fail "没有找到 Clash 原始脚本备份：$ClashState"
    }
    Remove-Item -LiteralPath $ClashBackup, $ClashAbsent, $ClashPath -Force -ErrorAction SilentlyContinue
    Restart-Clash
}

# ── 8. 启动采集端 ───────────────────────────────────────────────────────
# 启动命令集中在这里，便于随 Collector 重构统一调整。
function Start-Collector {
    Write-Host ''
    Write-Host '启动采集端，请保持本窗口打开（Ctrl+C 结束）。' -ForegroundColor Green
    Write-Host ''
    & uv run --package badminton-collector -- python -m collector.app
    exit $LASTEXITCODE
}

# ── main ────────────────────────────────────────────────────────────────
Write-Host ''
Write-Host '========== Badminton Collector ==========' -ForegroundColor DarkCyan

if ($RestoreClash) { Restore-ClashScript; exit 0 }

Require-Clash
Ensure-Uv
Sync-Dependencies
Release-Ports
Ensure-Certificate
Configure-Clash
Start-Collector
