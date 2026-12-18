$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
Remove-Item Env:VIRTUAL_ENV, Env:PYTHONHOME, Env:PYTHONPATH, Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
$bin = Join-Path $env:USERPROFILE '.local\bin'
$env:Path = "$bin;$env:Path"

function Invoke-Tool($exe) {
    & $exe @args
    if ($LASTEXITCODE) { throw "$exe 退出码 $LASTEXITCODE" }
}

function Ensure-VCRuntime($python) {
    $bytes = [IO.File]::ReadAllBytes($python)
    $pe = [BitConverter]::ToInt32($bytes, 0x3c)
    $arch = switch ([BitConverter]::ToUInt16($bytes, $pe + 4)) {
        0x8664 { 'x64' } 0xaa64 { 'arm64' } 0x14c { 'x86' }
        default { throw "无法识别 Python 架构：$python" }
    }
    $key = "HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\$arch"
    if ($arch -eq 'x86' -and [Environment]::Is64BitOperatingSystem) {
        $key = 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\VisualStudio\14.0\VC\Runtimes\x86'
    }
    $min = [version]'14.40'
    $vc = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
    $version = if ($vc.Version) { [version]$vc.Version.TrimStart('v') } else { $null }
    if ($vc.Installed -eq 1 -and $version -and $version -ge $min) { return }
    Write-Host "安装 Microsoft Visual C++ 运行库 ($arch)..."
    $exe = Join-Path $env:TEMP "vc_redist.$arch.exe"
    try {
        Invoke-WebRequest -UseBasicParsing "https://aka.ms/vs/17/release/vc_redist.$arch.exe" -OutFile $exe -TimeoutSec 60
        $sig = Get-AuthenticodeSignature -LiteralPath $exe
        if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation\b') {
            throw 'Visual C++ 运行库安装包数字签名校验失败'
        }
        try { $proc = Start-Process $exe -Verb RunAs -Wait -PassThru -ArgumentList '/install /quiet /norestart' }
        catch { throw '需要管理员权限安装 Visual C++ 运行库，已取消或提权失败' }
        if ($proc.ExitCode -eq 3010) {
            Write-Host 'Visual C++ 运行库已安装，但系统需要重启才能完全生效。请重启 Windows 后重新运行启动脚本。'
        } elseif ($proc.ExitCode -ne 0) {
            throw "Visual C++ 运行库安装失败，退出码 $($proc.ExitCode)"
        }
    } finally {
        Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue
    }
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
    $install = {
        try { Invoke-Tool uv.exe python install 3.11 --reinstall --mirror https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/ | Out-Host }
        catch { Invoke-Tool uv.exe python install 3.11 --reinstall | Out-Host }
    }
    try { $python = Invoke-Tool uv.exe @find } catch { & $install; $python = Invoke-Tool uv.exe @find }
    Ensure-VCRuntime $python
    try { Invoke-Tool $python -I -c 'import re,json,ssl,sqlite3,asyncio,sys; assert sys.version_info[:2]==(3,11)' | Out-Host }
    catch { & $install; $python = Invoke-Tool uv.exe @find }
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
