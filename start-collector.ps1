# 独立采集端或单机托盘共用的准备步骤。
param([switch]$PrepareOnly)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
. (Join-Path $PSScriptRoot 'scripts\ensure-python.ps1')
$CaFile = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'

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
    $mitmdump = Join-Path $PSScriptRoot 'apps\collector\.venv\Scripts\mitmdump.exe'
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

function Ensure-Certificate {
    if (-not (Test-Path -LiteralPath $CaFile)) { New-Certificate }
    $thumbprint = Get-Thumbprint $CaFile
    if (-not $thumbprint) { Fail "无法读取 CA 指纹：$CaFile" }
    if (Test-Trusted $thumbprint) { return }
    Add-Type -AssemblyName System.Windows.Forms
    $prompt = "仅用于采集本机企业微信预约登录凭证。是否允许将 mitmproxy CA 安装到本机受信任的根证书？`n$CaFile`n指纹：$thumbprint"
    if ([Windows.Forms.MessageBox]::Show($prompt, '首次安装', 'YesNo', 'Question', 'Button2') -ne 'Yes') { Fail '已取消证书安装' }
    $cert = Start-Process -FilePath "$env:SystemRoot\System32\certutil.exe" -Verb RunAs -WindowStyle Hidden `
        -ArgumentList '-addstore', 'Root', ('"{0}"' -f $CaFile) -Wait -PassThru
    if ($cert.ExitCode -ne 0 -or -not (Test-Trusted $thumbprint)) { Fail 'CA 安装或指纹校验失败' }
}

if (-not $PrepareOnly) { Ensure-Uv }
Sync-ProjectPython 'apps/collector'
Ensure-Certificate
if (-not $PrepareOnly) {
    & uv run --no-sync --project apps/collector -- python -m collector.app
    exit $LASTEXITCODE
}
