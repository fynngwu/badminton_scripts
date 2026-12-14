# Windows 单机入口。托盘独立于两个 Python 进程，负责退出和更新。
[CmdletBinding(PositionalBinding = $false)]
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments = @())

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
. (Join-Path $PSScriptRoot 'scripts\ensure-python.ps1')
$title = '场馆预约助手'
$port = 8000
if ($Arguments -join ' ' -match '--port[= ](\d+)') { $port = $Matches[1] }
$url = "http://127.0.0.1:$port/"
$created = $false
$mutex = [Threading.Mutex]::new($true, 'Local\BadmintonServer', [ref]$created)
if (-not $created) { Start-Process $url; return }
$session = Join-Path $PSScriptRoot ('.setup-state\' + [guid]::NewGuid())
$children = @()
$restart = $false

function Show-Error($message) {
    Write-Host $message
    [void][Windows.Forms.MessageBox]::Show($message, $title, 'OK', 'Error')
}

function Start-ServiceProcess($name, $options) {
    $exe = Join-Path $PSScriptRoot "apps\$name\.venv\Scripts\python.exe"
    $child = Start-Process $exe -WindowStyle Hidden -PassThru -ArgumentList "-m $name.app $options"
    $script:children += $child
    $deadline = (Get-Date).AddSeconds(60)
    while (-not (Test-Path -LiteralPath "$session\$name.ready")) {
        if ($child.HasExited -or (Get-Date) -ge $deadline) { throw "$name 启动失败或超时，请查看日志" }
        [Windows.Forms.Application]::DoEvents()
        if ($script:quit) { return }
        Start-Sleep -Milliseconds 200
    }
}

function Stop-Application {
    $tray.Text = "$title · 正在退出"
    [IO.File]::WriteAllText((Join-Path $session stop), '')
    foreach ($child in $children) {
        if (-not $child.WaitForExit(30000)) { throw "等待进程 $($child.Id) 退出超时，已停止更新" }
    }
    Remove-Item -LiteralPath $session -Recurse -Force
}

function Update-Application {
    $tray.Text = "$title · 正在更新"
    $env:GIT_TERMINAL_PROMPT = '0'
    $env:GCM_INTERACTIVE = 'never'
    $env:COURT_UPDATE_ERROR = ''
    try {
        if ((& git branch --show-current) -ne 'main') { throw '当前分支不是 main' }
        $dirty = & git status --porcelain -uno
        if ($LASTEXITCODE -ne 0 -or $dirty) { throw '无法确认工作区干净，请检查本地修改' }
        $ErrorActionPreference = 'Continue'
        $output = & git pull --ff-only origin main 2>&1
        if ($LASTEXITCODE -ne 0) { throw ($output -join "`n") }
        Write-Host ($output -join "`n")
    } catch {
        $env:COURT_UPDATE_ERROR = '上次更新失败，已保留原版本，详情见 logs/launcher.log'
        $script:pullError = $_.Exception.Message -replace '(https?://)[^/\s@]+@', '$1***@'
        Write-Host $pullError
    }
}

$tray = [Windows.Forms.NotifyIcon]::new()
try {
    New-Item -ItemType Directory -Path $session -Force | Out-Null
    New-Item -ItemType Directory -Path 'logs' -Force | Out-Null
    Start-Transcript -Path 'logs\launcher.log' -Append | Out-Null
    $logging = $true
    $tray.Icon = [Drawing.SystemIcons]::Application
    $tray.Text = "$title · 正在启动"
    $tray.ContextMenuStrip = [Windows.Forms.ContextMenuStrip]::new()
    $open = { try { Start-Process $url } catch { Show-Error "无法打开浏览器，请访问 $url" } }
    $tray.add_DoubleClick($open)
    $menu = $tray.ContextMenuStrip.Items
    $menu.Add('打开网页').add_Click($open)
    $menu.Add('查看日志').add_Click({
        foreach ($path in 'logs\debug.log', 'collector.log', 'logs\launcher.log') {
            if (Test-Path -LiteralPath $path) { Start-Process notepad.exe -ArgumentList ('"{0}"' -f (Resolve-Path -LiteralPath $path).Path) }
        }
    })
    $menu.Add('退出程序').add_Click({ $script:quit = $true })
    $tray.Visible = $true
    Ensure-Uv
    Sync-ProjectPython 'apps/server'
    & (Join-Path $PSScriptRoot 'start-collector.ps1') -PrepareOnly
    $env:COURT_SESSION = $session
    Start-ServiceProcess 'collector' ''
    if ($quit) { return }
    Start-ServiceProcess 'server' "--host 0.0.0.0 --data-dir . --config-template apps/server/config.example.toml $Arguments"
    if ($quit) { return }
    $tray.Text = "$title · 运行中"
    & $open
    while (-not $quit) {
        [Windows.Forms.Application]::DoEvents()
        if (Test-Path -LiteralPath "$session\update") { $restart = $true; break }
        if ($children.HasExited -contains $true) { throw '服务意外退出，请查看日志' }
        Start-Sleep -Milliseconds 300
    }
} catch {
    $failure = $_.Exception.Message
} finally {
    try {
        if (Test-Path -LiteralPath $session) { Stop-Application }
        if ($restart) { Update-Application }
    } catch {
        $restart = $false
        $failure = $_.Exception.Message
    }
    if ($failure) { Show-Error $failure }
    $tray.Dispose()
    if ($logging) { Stop-Transcript | Out-Null }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
    if ($restart) {
        Start-Process -FilePath $env:ComSpec -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -ArgumentList "/d /c start.cmd $Arguments"
        if ($pullError) { Show-Error "$env:COURT_UPDATE_ERROR`n$pullError" }
    }
}
