# Badminton Collector 一键启动（Windows 10/11），由 start-collector.cmd 调用。
# 每一步先检查实际状态，已完成的部分直接跳过；可重复运行，不会重复安装或覆盖配置。
#   1. uv、uv-managed Python 3.11、uv sync --package badminton-collector
#   2. .collector\collector.toml（缺失或为空时从示例模板生成）
#   3. Clash Verge Rev（winget 安装）与配置目录初始化
#   4. mitmproxy CA（缺失时生成），经用户授权后加入 LocalMachine\Root
#   5. Clash 全局扩展脚本（首次接管时备份），注入预约域名代理规则
#   6. 前台运行采集端，mitmdump 由采集端自己启停
#
# 参数：-Check 只查看状态；-RestoreClash 恢复首次运行前的 Clash 脚本；
#       -Resync 强制重新同步依赖；-InstallCert 用户此前拒绝信任后重新确认。
[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$RestoreClash,
    [switch]$Resync,
    [switch]$InstallCert,
    [switch]$Elevated
)

$ErrorActionPreference = 'Stop'
$Utf8 = New-Object System.Text.UTF8Encoding($false)
Set-Location -LiteralPath (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Root = (Get-Location).Path

$DataDir     = Join-Path $Root '.collector'
$ConfigPath  = Join-Path $DataDir 'collector.toml'
$Template    = Join-Path $Root 'apps\collector\collector.example.toml'
$Addon       = Join-Path $Root 'apps\collector\src\collector\mitm_addon.py'
$ReadyFile   = Join-Path $DataDir 'uv-synced'
$LockFile    = Join-Path $Root 'uv.lock'
$ClashState  = Join-Path $Root '.setup-state\clash'
$ClashBackup = Join-Path $ClashState 'Script.js.original'
$ClashAbsent = Join-Path $ClashState 'Script.js.original_absent.flag'
$ClashPath   = Join-Path $ClashState 'script_path.txt'
$ClashFolder = 'io.github.clash-verge-rev.clash-verge-rev'
$ClashExeName = 'clash-verge'
$ClashPackage = 'ClashVergeRev.ClashVergeRev'
$ProxyName   = 'MITM-Reservation'
$BlockBegin  = '// BADMINTON_SETUP_BEGIN'
$BlockEnd    = '// BADMINTON_SETUP_END'
$Python      = '3.11'
$WorkspaceRun = @('run', '--no-sync', '--package', 'badminton-collector', '--')

function Step($m) { Write-Host "[collector] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "[ OK ] $m" -ForegroundColor Green }
function Note($m) { Write-Host "[INFO] $m" -ForegroundColor Gray }
function Warn($m) { Write-Host "[WARN] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "[FAIL] $m" -ForegroundColor Red; exit 1 }

function Test-Admin {
    $p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# 无人值守（stdin 被重定向）时视为未同意，不挂起。
function Confirm([string]$Question, [string[]]$Choices) {
    if ([Console]::IsInputRedirected) { return $null }
    $Options = @(for ($i = 0; $i -lt $Choices.Count; $i++) {
            [System.Management.Automation.Host.ChoiceDescription]::new("&$($i + 1)", $Choices[$i])
        })
    $Answer = $Host.UI.PromptForChoice('Badminton Collector', $Question, $Options, -1)
    if ($Answer -lt 0 -or $Answer -ge $Choices.Count) { return $null }
    return $Choices[$Answer]
}

# Python tomllib 与 Clash 的 Node 都能直接读取无 BOM UTF-8；内容不变时不重写文件。
function Write-IfChanged([string]$Path, [string]$Text) {
    if ((Test-Path -LiteralPath $Path) -and
        (Get-Content -LiteralPath $Path -Raw -Encoding UTF8) -ceq $Text) { return }
    New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
    [IO.File]::WriteAllText($Path, $Text, $Utf8)
}

# ── uv / Python ─────────────────────────────────────────────────────────
function Find-Uv {
    $cmd = Get-Command uv.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @((Join-Path $env:LOCALAPPDATA 'uv\uv.exe'),
            (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
            (Join-Path $Root '.uv\uv.exe'))) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    return $null
}

function Install-Uv {
    Step '未检测到 uv，使用 Astral 官方安装器'
    $env:UV_INSTALL_DIR = Join-Path $env:LOCALAPPDATA 'uv'
    $env:UV_NO_MODIFY_PATH = '1'
    try { Invoke-RestMethod 'https://astral.sh/uv/install.ps1' | Invoke-Expression }
    catch { Fail "uv 安装失败：$($_.Exception.Message)" }
    finally {
        Remove-Item Env:\UV_INSTALL_DIR, Env:\UV_NO_MODIFY_PATH -ErrorAction SilentlyContinue
    }
    if (-not (Find-Uv)) { Fail 'uv 安装完成，但找不到 uv.exe' }
    return (Find-Uv)
}

# 标记文件不早于 uv.lock 的最后修改时间，才认为依赖是最新的。
function Test-Synced {
    if (-not (Test-Path -LiteralPath $ReadyFile)) { return $false }
    try {
        $stamp = [datetime]::ParseExact((Get-Content -LiteralPath $ReadyFile -Raw).Trim(),
            'o', [Globalization.CultureInfo]::InvariantCulture)
        return $stamp -ge (Get-Item -LiteralPath $LockFile).LastWriteTimeUtc
    } catch { return $false }
}

function Sync-Dependencies($Uv) {
    if ($Resync) { Remove-Item -LiteralPath $ReadyFile -Force -ErrorAction SilentlyContinue }
    if (Test-Synced) { Ok '依赖已是最新'; return }
    Step 'uv sync --package badminton-collector（首次约 1-3 分钟）'
    # 优先按 uv.lock 安装；锁文件不可解析时回退为按 pyproject 重新解析。
    & $Uv sync --package badminton-collector --locked
    if ($LASTEXITCODE -ne 0) {
        Warn '按 uv.lock 安装失败，改用当前 pyproject 约束重新解析'
        & $Uv sync --package badminton-collector
        if ($LASTEXITCODE -ne 0) { Fail 'uv sync 失败，请检查上方 uv 输出与网络连接' }
    }
    Set-Content -LiteralPath $ReadyFile -Value ([datetime]::UtcNow.ToString('o')) -Encoding ASCII
    Ok '依赖已同步'
}

function Initialize-Config {
    if (-not (Test-Path -LiteralPath $Template)) { Fail "缺少配置模板：$Template" }
    if (Test-Path -LiteralPath $ConfigPath) {
        if ((Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8) -match '\S') {
            Ok "保留现有配置：$ConfigPath"; return
        }
        Note "现有 $ConfigPath 为空，按模板重建"
    }
    Write-IfChanged $ConfigPath (Get-Content -LiteralPath $Template -Raw -Encoding UTF8)
    Ok "已从模板生成配置：$ConfigPath"
}

# 端口语义只由采集端自己的配置解析决定，避免脚本与 Python 各有一套解读。
function Read-ProxyPort($Uv) {
    $code = 'from pathlib import Path; import sys; from collector.app import Settings; ' +
            'print(Settings.from_file(Path(sys.argv[1])).mitm_port)'
    # 只取标准输出最后一行；uv 的提示与 Python 的报错都走标准错误，不参与解析。
    $out = @(& $Uv @WorkspaceRun python -c $code $ConfigPath)
    if ($LASTEXITCODE -ne 0 -or -not $out) {
        Fail "collector.toml 无法被采集端解析：$ConfigPath（运行 start-collector.cmd -Check 查看详情）"
    }
    return [int]($out[-1].Trim())
}

# 目标域名与采集端 mitm_addon 同源，避免两处漂移。
function Read-ReservationHost {
    $m = [regex]::Match((Get-Content -LiteralPath $Addon -Raw -Encoding UTF8),
        '(?m)^RESERVATION_HOST\s*=\s*"([^"]+)"')
    if (-not $m.Success) { Fail "无法从 $Addon 读取 RESERVATION_HOST" }
    return $m.Groups[1].Value
}

# ── Clash Verge Rev ─────────────────────────────────────────────────────
function Find-ClashExe {
    foreach ($p in @(Get-Process -Name $ClashExeName -ErrorAction SilentlyContinue)) {
        try { if ($p.Path -and (Test-Path -LiteralPath $p.Path)) { return $p.Path } } catch { }
    }
    $dirs = @()
    foreach ($key in @(
            'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge',
            'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge',
            'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge')) {
        $item = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
        if ($item.InstallLocation) {
            $dirs += [Environment]::ExpandEnvironmentVariables(([string]$item.InstallLocation).Trim('"'))
        }
    }
    $dirs += @((Join-Path $env:ProgramFiles 'Clash Verge'),
        (Join-Path ${env:ProgramFiles(x86)} 'Clash Verge'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Clash Verge'))
    foreach ($dir in $dirs) {
        foreach ($name in @("$ClashExeName.exe", 'Clash Verge.exe')) {
            $exe = Join-Path $dir $name
            if ($dir -and (Test-Path -LiteralPath $exe)) { return $exe }
        }
    }
    return $null
}

function Install-Clash {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) {
        Fail '未找到 winget（应用安装程序）。请从 Microsoft Store 安装“应用安装程序”后重试'
    }
    Step "未检测到 Clash Verge Rev，使用 winget 安装官方版本：$ClashPackage"
    Note '官方安装程序为整机安装，会弹出一次 Windows 管理员授权提示'
    & $winget.Source install --id $ClashPackage -e --source winget `
        --accept-package-agreements --accept-source-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0) {
        Fail "winget 安装失败。请先运行 winget install --id $ClashPackage -e 后重试"
    }
    if (-not (Find-ClashExe)) { Fail 'winget 报告安装完成，但没有找到 Clash Verge 可执行文件' }
    Ok 'Clash Verge Rev 已安装'
}

function Get-ClashRoot {
    $candidates = @()
    if ($env:CLASH_VERGE_CONFIG_DIR) { $candidates += $env:CLASH_VERGE_CONFIG_DIR }
    $candidates += @((Join-Path $env:APPDATA $ClashFolder), (Join-Path $env:LOCALAPPDATA $ClashFolder))
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath (Join-Path $c 'profiles')) { return $c }
    }
    return $candidates[0]
}

function Test-ClashProfile([string]$Root) {
    $profiles = Join-Path $Root 'profiles'
    $index = Join-Path $Root 'profiles.yaml'
    if (-not (Test-Path -LiteralPath $index) -or
        @(Get-ChildItem -LiteralPath $profiles -File -Filter '*.yaml' -ErrorAction SilentlyContinue).Count -eq 0) {
        return $false
    }
    return ((Get-Content -LiteralPath $index -Raw -Encoding UTF8) -match '(?m)^\s*current\s*:')
}

# 启动 Clash 让它自己创建配置目录；用户已经打开时不动它。
function Initialize-ClashProfile([string]$Root, $Exe) {
    if (Test-ClashProfile $Root) { Ok "Clash 配置已就绪：$Root"; return $true }
    if (-not $Exe) { Warn '未找到 Clash Verge 可执行文件，无法自动初始化配置目录'; return $false }
    if (-not (Get-Process -Name $ClashExeName -ErrorAction SilentlyContinue)) {
        Step '启动 Clash Verge 以初始化配置目录（首次需要十几秒）'
        try { Start-Process -FilePath $Exe | Out-Null }
        catch { Warn "启动 Clash Verge 失败：$($_.Exception.Message)"; return $false }
    }
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $deadline) {
        if (Test-ClashProfile $Root) { Ok "Clash 配置目录已初始化：$Root"; return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

# 没有订阅的全新环境无法自动就绪：由用户把 Clash 配好后再继续。
function Confirm-ClashReady {
    $answer = Confirm 'Clash Verge 还没有可用配置（全新环境需先导入订阅）。请切换到 Clash Verge 导入并启用配置，完成后选择“已配置，继续”。' @(
        '已配置，继续', '跳过 Clash 规则，仍启动采集端', '退出')
    switch ($answer) {
        '已配置，继续' { return $true }
        '跳过 Clash 规则，仍启动采集端' {
            Warn '已跳过 Clash 规则：未配置代理前采集端拿不到 Token'
            return $true
        }
        default { Fail 'Clash 尚未配置完成，已退出。配置订阅后重新运行 start-collector.cmd 即可' }
    }
}

# ── mitmproxy CA ────────────────────────────────────────────────────────
function Get-CaFile {
    $homes = @()
    if ($env:MITMPROXY_HOME) { $homes += $env:MITMPROXY_HOME }
    $homes += (Join-Path $env:USERPROFILE '.mitmproxy')
    foreach ($home in $homes) {
        $cert = Join-Path $home 'mitmproxy-ca-cert.cer'
        if (Test-Path -LiteralPath $cert) { return $cert }
    }
    return $null
}

# 沿用旧版：只认当前证书的指纹，与当前 CA 不匹配的旧 CA 不算已信任。
function Get-Thumbprint([string]$CaFile) {
    try { return (Get-PfxCertificate -FilePath $CaFile).Thumbprint.ToUpper() }
    catch { return $null }
}

function Test-Trusted([string]$Thumbprint) {
    if (-not $Thumbprint) { return $false }
    foreach ($store in @('LocalMachine', 'CurrentUser')) {
        if (Get-ChildItem -Path "Cert:\$store\Root" -ErrorAction SilentlyContinue |
                Where-Object { $_.Thumbprint.ToUpper() -eq $Thumbprint }) { return $true }
    }
    return $false
}

# listen-port 0 让 mitmdump 自选空闲端口生成证书后立即退出，不占用 8080。
function New-Ca($Uv) {
    Step '生成 mitmproxy CA（仅首次运行，约 10 秒）'
    $code = 'from mitmproxy.tools.main import mitmdump; mitmdump()'
    $arguments = $WorkspaceRun + @('python', '-c', "`"$code`"", '-q', '--listen-host', '127.0.0.1',
        '--listen-port', '0', '--set', 'termlog_verbosity=error', '--set', 'flow_detail=0')
    $proc = Start-Process -FilePath $Uv -PassThru -NoNewWindow -ArgumentList $arguments
    try {
        $deadline = (Get-Date).AddSeconds(45)
        while ((Get-Date) -lt $deadline -and -not $proc.HasExited -and -not (Get-CaFile)) {
            Start-Sleep -Milliseconds 300
        }
    } finally {
        if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
        Wait-Process -Id $proc.Id -Timeout 10 -ErrorAction SilentlyContinue
    }
    $cert = Get-CaFile
    if (-not $cert) { Fail 'mitmproxy 未能生成 CA；请确认网络可用后重试' }
    Ok "mitmproxy CA 已生成：$cert"
    return $cert
}

# 首次信任必须明确告知并取得授权；管理员权限只用于写 LocalMachine\Root。
function Confirm-CaTrust([string]$CaFile, [string]$Thumbprint) {
    if ($Elevated -or $InstallCert) { return }
    Note '采集端需要在本机解密预约请求才能拿到登录 Token。同意后：'
    Note '  · 该 mitmproxy CA 加入本机受信任根证书 LocalMachine\Root（需要管理员）'
    Note '  · 弹出一次 Windows 管理员授权，在新窗口继续剩余步骤'
    Note '  · 指纹记录到 .setup-state\ca_thumbprint.txt，便于日后精确撤销'
    Note "  CA：$CaFile"
    Note "  指纹：$Thumbprint"
    if ((Confirm '是否信任该 mitmproxy CA？' @('信任并继续', '不信任并退出')) -ne '信任并继续') {
        Fail '未获授权，已取消。之后可运行 start-collector.cmd -InstallCert 重新确认'
    }
}

function Install-Ca([string]$CaFile, [string]$Thumbprint) {
    if (-not (Test-Admin)) { Resume-Elevated }
    Step "把 mitmproxy CA 写入 LocalMachine\Root：$CaFile"
    & certutil.exe -addstore -f Root $CaFile | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Trusted $Thumbprint)) { Fail 'CA 安装或指纹校验失败' }
    Set-Content -LiteralPath (Join-Path $Root '.setup-state\ca_thumbprint.txt') `
        -Value $Thumbprint -Encoding ASCII
    Ok 'mitmproxy CA 已加入受信任根证书'
}

# 已获授权：提权重跑整条流程，其余步骤在提权窗口里会被状态检查直接跳过。
function Resume-Elevated {
    $exe = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh' } else { 'powershell.exe' }
    $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"", '-Elevated')
    if ($Resync) { $arguments += '-Resync' }
    Step '需要管理员权限把 mitmproxy CA 写入 LocalMachine\Root，正在请求提权'
    Note '提权窗口会继续同一套流程，采集端也运行在那里；本窗口可以关闭'
    try {
        $proc = Start-Process -FilePath $exe -Verb RunAs -PassThru -ArgumentList ($arguments -join ' ')
    } catch { Fail "未获得管理员权限：$($_.Exception.Message)。未做任何修改" }
    exit $proc.ExitCode
}

# ── Clash 全局扩展脚本 ──────────────────────────────────────────────────
function Get-ScriptPath([string]$Root) { return (Join-Path $Root 'profiles\Script.js') }

# 只在第一次接管时备份原始脚本；重复运行绝不覆盖备份。
function Backup-ClashScript([string]$ScriptPath) {
    if ((Test-Path -LiteralPath $ClashBackup) -or (Test-Path -LiteralPath $ClashAbsent)) { return }
    New-Item -ItemType Directory -Path $ClashState -Force | Out-Null
    if (Test-Path -LiteralPath $ScriptPath) {
        Copy-Item -LiteralPath $ScriptPath -Destination $ClashBackup -Force
        Ok "已备份 Clash 原始全局扩展脚本：$ClashBackup"
    } else {
        Set-Content -LiteralPath $ClashAbsent -Value '1' -Encoding ASCII
        Ok 'Clash 原本没有 Script.js，已记录原始状态'
    }
}

function Set-ClashScript([string]$Root, [string]$ReservationHost, [int]$Port) {
    $script = Get-ScriptPath $Root
    New-Item -ItemType Directory -Path (Split-Path -Parent $script) -Force | Out-Null
    Backup-ClashScript $script
    Set-Content -LiteralPath $ClashPath -Value $script -Encoding UTF8

    $block = @"
$BlockBegin
  // 由 badminton_scripts/start-collector.ps1 注入：把预约域名的请求转发给本机 mitmdump。
  // 再次运行启动脚本会就地更新本段；撤销方式：start-collector.cmd -RestoreClash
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
    $text = ''
    if (Test-Path -LiteralPath $script) { $text = Get-Content -LiteralPath $script -Raw -Encoding UTF8 }

    if ($text.Contains($BlockBegin)) {
        $pattern = [regex]::Escape($BlockBegin) + '(?s).*?' + [regex]::Escape($BlockEnd)
        Write-IfChanged $script ([regex]::Replace($text, $pattern, { param($m) $block }))
    } elseif ([string]::IsNullOrWhiteSpace($text)) {
        Write-IfChanged $script ("function main(config, profileName) {`r`n$block`r`n  return config;`r`n}`r`n")
        Ok "已创建 Clash 全局扩展脚本：$script"
    } elseif ([regex]::IsMatch($text, 'function\s+main\s*\(')) {
        # 原脚本可能在自己逻辑里改写 rules/proxies：重命名原 main 再包一层，
        # 让原逻辑先执行、预约规则最后追加，保证规则不会被覆盖。
        $renamed = [regex]::Replace($text, 'function\s+main\s*\(', 'function __badminton_original_main(', 1)
        $wrapper = "`r`n`r`nfunction main(config, profileName) {`r`n" +
            "  config = __badminton_original_main(config, profileName) || config;`r`n" +
            "$block`r`n  return config;`r`n}`r`n"
        Write-IfChanged $script ($renamed + $wrapper)
        Ok "已在原有 Clash main(config) 之后追加预约规则：$script"
    } else {
        Warn '现有 Script.js 不是常见的 function main(...) 写法，将替换为预约脚本（原文件已备份）'
        Write-IfChanged $script ("function main(config, profileName) {`r`n$block`r`n  return config;`r`n}`r`n")
    }

    $written = Get-Content -LiteralPath $script -Raw -Encoding UTF8
    if (-not $written.Contains($BlockBegin) -or -not $written.Contains("port: $Port,") -or
        $written -notmatch 'function\s+main\s*\(') {
        Fail "Clash Script.js 写入后校验失败；原始备份仍在 $ClashState"
    }
    Ok "Clash 全局扩展脚本已配置：$script"
}

function Restart-Clash {
    $procs = @(Get-Process -Name $ClashExeName -ErrorAction SilentlyContinue)
    if ($procs.Count -eq 0) { Note 'Clash Verge 未运行：规则会在下次启动 Clash 时生效'; return }
    $exe = Find-ClashExe
    if (-not $exe) { Warn '无法取得 Clash Verge 路径，请手动重启 Clash Verge'; return }
    Step '重启 Clash Verge 使全局扩展脚本生效'
    $procs | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    Start-Process -FilePath $exe | Out-Null
    Ok 'Clash Verge 已重启'
}

# 规则生效需要：标记块在、端口与 collector.toml 一致、域名与采集端一致、
# 内核实际配置已加载该代理、Clash 正在运行；缺少任何一项都明确列出。
function Test-ClashConfig([string]$Root, [string]$ReservationHost, [int]$Port) {
    $problems = @()
    $script = Get-ScriptPath $Root
    if (-not (Test-Path -LiteralPath $script)) {
        $problems += "缺少全局扩展脚本：$script"
    } else {
        $text = Get-Content -LiteralPath $script -Raw -Encoding UTF8
        if (-not $text.Contains($BlockBegin)) { $problems += '全局扩展脚本中没有预约规则段' }
        if ($Port -gt 0 -and -not $text.Contains("port: $Port,")) {
            $problems += "代理端口与 collector.toml 的 $Port 不一致"
        }
        if (-not $text.Contains("DOMAIN,$ReservationHost,")) { $problems += "规则目标不是 $ReservationHost" }
    }
    $runtime = Join-Path $Root '.config\config.yaml'
    if ((Test-Path -LiteralPath $runtime) -and
        -not (Get-Content -LiteralPath $runtime -Raw -Encoding UTF8).Contains($ProxyName)) {
        $problems += 'Clash 内核配置还没有预约代理：需要重启 Clash Verge'
    }
    if (-not (Get-Process -Name $ClashExeName -ErrorAction SilentlyContinue)) {
        $problems += 'Clash Verge 未在运行'
    }
    return $problems
}

# ── 恢复 ────────────────────────────────────────────────────────────────
function Restore-ClashScript {
    $root = Get-ClashRoot
    $script = Get-ScriptPath $root
    if (Test-Path -LiteralPath $ClashPath) {
        $recorded = (Get-Content -LiteralPath $ClashPath -Raw -Encoding UTF8).Trim()
        if ($recorded) { $script = $recorded }
    }
    if (Test-Path -LiteralPath $ClashBackup) {
        Copy-Item -LiteralPath $ClashBackup -Destination $script -Force
        Ok "已恢复首次运行前的 Clash 全局扩展脚本：$script"
    } elseif (Test-Path -LiteralPath $ClashAbsent) {
        Remove-Item -LiteralPath $script -Force -ErrorAction SilentlyContinue
        Ok '首次运行前没有 Script.js，已删除本脚本创建的全局扩展脚本'
    } elseif ((Test-Path -LiteralPath $script) -and
        (Get-Content -LiteralPath $script -Raw -Encoding UTF8).Contains($BlockBegin)) {
        $text = Get-Content -LiteralPath $script -Raw -Encoding UTF8
        $pattern = '(?s)\s*' + [regex]::Escape($BlockBegin) + '.*?' + [regex]::Escape($BlockEnd) + '\s*'
        Write-IfChanged $script ([regex]::Replace($text, $pattern, "`r`n", 1))
        Ok '没有原始备份，已移除预约规则段'
    } else {
        Warn '没有找到 Clash Script.js 或其备份，无需恢复'; return
    }
    Remove-Item -LiteralPath $ClashBackup, $ClashAbsent, $ClashPath -Force -ErrorAction SilentlyContinue
    Restart-Clash
}

# 结束上次由本数据目录启动、仍在运行的采集端，避免端口冲突。
function Stop-PreviousCollector {
    $manifest = Join-Path $DataDir 'collector.pid.json'
    if (-not (Test-Path -LiteralPath $manifest)) { return }
    try {
        $pid = [int](Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).pid
        $proc = Get-Process -Id $pid -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -eq 'python') {
            Step "结束本数据目录下仍在运行的采集端 PID=$pid"
            Stop-Process -Id $pid -Force
            Wait-Process -Id $pid -Timeout 10 -ErrorAction SilentlyContinue
        }
    } catch { Note "忽略无法解析的 $manifest" }
    Remove-Item -LiteralPath $manifest -Force -ErrorAction SilentlyContinue
}

function Show-State {
    Step '当前状态'
    Note "uv              : $Uv"
    Note "Python          : $PythonState"
    Note "依赖            : $DependencyState"
    Note "collector.toml  : $ConfigPath"
    Note "Clash Verge     : $ClashInstalled"
    Note "Clash 配置      : $ConfigRoot"
    Note "mitmproxy CA    : $CaState"
    Note "CA 信任         : $TrustState"
    Note "代理            : $ReservationHost -> 127.0.0.1:$ProxyPort"
    Note '设备通道：ws://<本机 Tailscale 地址>:8766/device（端口见 collector.toml）'
}

# ── main ────────────────────────────────────────────────────────────────
Write-Host ''
Write-Host '========== Badminton Collector ==========' -ForegroundColor DarkCyan

if ($RestoreClash) { Restore-ClashScript; exit 0 }

$ReservationHost = Read-ReservationHost
$ConfigRoot = Get-ClashRoot
$ProxyPort = 0
$Uv = Find-Uv
$PythonState = '未就绪'
$DependencyState = '待同步'
$ClashInstalled = '未安装'
$CaFile = Get-CaFile
$Thumbprint = if ($CaFile) { Get-Thumbprint $CaFile } else { $null }
$CaState = if ($Thumbprint) { $CaFile } else { '尚未生成（首次运行会生成）' }
$TrustState = if (Test-Trusted $Thumbprint) { '已受信任' } else { '未受信任' }
$ProfileReady = Test-ClashProfile $ConfigRoot
$SkippedClash = $false

# 1. uv、Python 3.11、依赖
if (-not $Check) {
    if (-not $Uv) { $Uv = Install-Uv }
    Ok "uv：$Uv（$(& $Uv --version)）"
    Step "确保 uv-managed Python $Python 可用"
    & $Uv python install $Python
    if ($LASTEXITCODE -ne 0) { Fail "uv 安装 Python $Python 失败，请检查网络连接" }
    Sync-Dependencies $Uv
    Initialize-Config
    $ProxyPort = Read-ProxyPort $Uv
    Ok "代理端口：$ProxyPort（来自 $ConfigPath）"
    $PythonState = '已就绪'
    $DependencyState = '已同步'
} elseif ($Uv) {
    if (Test-Synced) { $DependencyState = '已同步' }
    if ((Test-Path -LiteralPath $ConfigPath) -and
        (Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8) -match '\S') {
        $ProxyPort = Read-ProxyPort $Uv
    }
    if ($ProxyPort -gt 0) { $PythonState = '可运行' }
}

# 2. Clash Verge Rev
if ((Find-ClashExe) -or (Test-Path -LiteralPath $ConfigRoot)) {
    $ClashInstalled = '已安装'
} elseif ($Check) {
    $ClashInstalled = '未安装（首次运行会用 winget 安装）'
} else {
    Install-Clash
    $ClashInstalled = '已安装'
}

# 3. Clash 配置文件
if (-not $Check -and -not $ProfileReady) {
    $ProfileReady = Initialize-ClashProfile $ConfigRoot (Find-ClashExe)
    if (-not $ProfileReady) {
        $ProfileReady = Confirm-ClashReady
        # 用户选择跳过时不再写入 Clash 规则，其余步骤照常。
        if ($ProfileReady -and -not (Test-ClashProfile $ConfigRoot)) { $SkippedClash = $true }
    }
}

# 4. mitmproxy CA
if (-not $Check) {
    if (-not $CaFile) {
        $CaFile = New-Ca $Uv
        $Thumbprint = Get-Thumbprint $CaFile
        if (-not $Thumbprint) { Fail "无法读取 mitmproxy CA 指纹：$CaFile" }
        $CaState = $CaFile
    }
    if (-not (Test-Trusted $Thumbprint)) {
        Confirm-CaTrust $CaFile $Thumbprint
        Install-Ca $CaFile $Thumbprint
        $TrustState = '已受信任（本次安装）'
    }
}

# 5. Clash 代理规则
$problems = @()
if (-not $Check -and -not $SkippedClash) {
    Set-ClashScript $ConfigRoot $ReservationHost $ProxyPort
    $problems = @(Test-ClashConfig $ConfigRoot $ReservationHost $ProxyPort)
    if ($problems.Count -gt 0) {
        Restart-Clash
        $problems = @(Test-ClashConfig $ConfigRoot $ReservationHost $ProxyPort)
    }
} elseif ((Test-Path -LiteralPath $ConfigRoot) -or $SkippedClash) {
    $problems = @(Test-ClashConfig $ConfigRoot $ReservationHost $ProxyPort)
}

Show-State
if ($problems.Count -gt 0) {
    Warn 'Clash 代理规则待处理：'
    $problems | ForEach-Object { Warn "  · $_" }
} elseif (-not $SkippedClash) {
    Ok 'Clash 代理规则已就绪'
}
if ($Check) { Ok '检查完成（未安装、未修改配置、未启动采集端）'; exit 0 }
if (-not $SkippedClash -and $problems.Count -gt 0) {
    Fail ("Clash 代理规则未就绪：{0}。修复后重新运行 start-collector.cmd" -f ($problems -join '；'))
}

# 6. 前台运行采集端（mitmdump 由采集端自己启停）。
Stop-PreviousCollector
Write-Host ''
Write-Host '启动采集端，请保持本窗口打开（Ctrl+C 结束）。' -ForegroundColor Green
Write-Host '首次使用：在本机已登录的预约页面正常操作一次，让采集端捕获 Token。' -ForegroundColor Gray
Write-Host ''
& $Uv run --package badminton-collector -- python -m collector.app --data-dir '.collector'
exit $LASTEXITCODE
