# Windows 环境准备。首次由 start.vbs 无控制台引导，后续由托盘调用。
param([switch]$Bootstrap)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path $PSScriptRoot -Parent)
Remove-Item Env:VIRTUAL_ENV, Env:PYTHONHOME, Env:PYTHONPATH, Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
$bin = Join-Path $env:USERPROFILE '.local\bin'
$env:Path = "$bin;$env:Path"

function Invoke-Tool($exe, $arguments, $until = $null) {
    $info = [Diagnostics.ProcessStartInfo]::new($exe, $arguments)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.StandardOutputEncoding = $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $p = [Diagnostics.Process]::Start($info)
    $err = $p.StandardError.ReadToEndAsync()
    $out = $p.StandardOutput.ReadToEndAsync()
    if ($until) {
        $deadline = (Get-Date).AddSeconds(45)
        while (-not $p.WaitForExit(250) -and -not (Test-Path -LiteralPath $until) -and (Get-Date) -lt $deadline) {}
        if (-not $p.HasExited) { $p.Kill() }
        $p.WaitForExit()
        if (Test-Path -LiteralPath $until) { return }
        throw "生成证书失败：$($err.Result)"
    }
    $p.WaitForExit()
    if ($err.Result) { Write-Host $err.Result }
    if ($p.ExitCode) { throw "$exe exited with code $($p.ExitCode): $($out.Result)" }
    return $out.Result.Trim()
}

function Ensure-Python {
    if (-not (Get-Command uv.exe -ErrorAction SilentlyContinue)) {
        $env:UV_INSTALL_DIR = $bin
        $env:UV_NO_MODIFY_PATH = '1'
        $mirror = 'https://mirrors.ustc.edu.cn/github-release/astral-sh/uv/LatestRelease/'
        $env:UV_DOWNLOAD_URL = $mirror
        try { Invoke-Tool "$PSHOME\powershell.exe" "-NoProfile -Command irm '${mirror}uv-installer.ps1' -TimeoutSec 20 -ErrorAction Stop | iex" | Out-Host }
        catch {
            $env:UV_DOWNLOAD_URL = $null
            Invoke-Tool "$PSHOME\powershell.exe" '-NoProfile -Command irm https://astral.sh/uv/install.ps1 -TimeoutSec 20 -ErrorAction Stop | iex' | Out-Host
        }
    }
    $find = 'python find --system --managed-python --no-project 3.11'
    try {
        $python = Invoke-Tool uv.exe $find
        Invoke-Tool $python '-I -c "import re,json,ssl,sqlite3,asyncio,sys; assert sys.version_info[:2]==(3,11)"' | Out-Host
    } catch {
        $install = 'python install 3.11 --reinstall'
        try { Invoke-Tool uv.exe "$install --mirror https://mirrors.ustc.edu.cn/github-release/astral-sh/python-build-standalone/" | Out-Host }
        catch { Invoke-Tool uv.exe $install | Out-Host }
        $python = Invoke-Tool uv.exe $find
    }
    return $python
}

function Sync-ProjectPython($project) {
    $venv = Join-Path $project '.venv'
    if (Test-Path -LiteralPath $venv) {
        try { Invoke-Tool "$venv\Scripts\python.exe" '-I -c "import ssl,sqlite3,asyncio"' | Out-Host }
        catch { Remove-Item -LiteralPath $venv -Recurse -Force }
    }
    $sync = "sync --inexact --project $project --python `"$python`""
    try { Invoke-Tool uv.exe "$sync --default-index https://pypi.tuna.tsinghua.edu.cn/simple" | Out-Host }
    catch { Invoke-Tool uv.exe "$sync --default-index https://pypi.org/simple" | Out-Host }
}

if ($Bootstrap) {
    New-Item -ItemType Directory -Force -Path logs,.setup-state | Out-Null
    Start-Transcript -Path logs\launcher.log -Append | Out-Null
    $python = Ensure-Python
    $exe = Join-Path (Split-Path $python -Parent) 'pythonw.exe'
    [IO.File]::WriteAllText((Join-Path $PWD '.setup-state\pythonw.txt'), $exe, [Text.Encoding]::Unicode)
}
