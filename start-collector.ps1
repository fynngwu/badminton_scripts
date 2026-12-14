# 独立采集端或单机托盘共用的准备步骤。
param([switch]$Tray, [Alias('-port')][int]$Port = 8000)
. (Join-Path $PSScriptRoot 'scripts\ensure-python.ps1')

function Clear-PreviousSession {
    # 旧版无 Job Object。先请求本目录内的旧服务退出，绝不按端口杀进程。
    Get-ChildItem .setup-state -Directory | Where-Object { $_.Name -match '^[a-f0-9-]{36}$' } |
        ForEach-Object { [IO.File]::WriteAllText((Join-Path $_.FullName stop), '') }
    $root = [regex]::Escape($PSScriptRoot)
    $legacy = Get-CimInstance Win32_Process | Sort-Object CreationDate
    $owned = @{}
    foreach ($item in $legacy) {
        $image = $item.ExecutablePath
        if (-not $image -or $item.ProcessId -eq $PID) { continue }
        $cmd = $item.CommandLine
        $exe = [regex]::Escape($image)
        $legacyTray = $item.Name -eq 'powershell.exe' -and $cmd -match "^`"?$exe`"? -NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File `"?$root\\start-server\.ps1`"?( |$)"
        $service = $image -match "^$root\\apps\\(collector|server)\\\.venv\\Scripts\\python\.exe$" -and $cmd -match "^`"?$exe`"? -m $($Matches[1])\.app( |$)"
        $mitm = $image -eq "$PSScriptRoot\apps\collector\.venv\Scripts\mitmdump.exe" -and $cmd -match " --mode local:WXWorkWeb.exe "
        if ($service -or $mitm -or $owned.ContainsKey($item.ParentProcessId)) {
            $owned[$item.ProcessId] = $true
        } elseif (-not $legacyTray) { continue }
        $process = Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue
        if ($process -and [math]::Abs(($process.StartTime - $item.CreationDate).TotalMilliseconds) -lt 1) {
            Write-Host "退出旧实例 $image PID $($process.Id)"
            if (-not $process.WaitForExit(3000)) { $process.Kill(); $process.WaitForExit() }
        }
    }
    $deadline = (Get-Date).AddSeconds(5)
    do {
        $busy = Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -in 8765,8766,$Port }
        if (-not $busy) { return }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    throw "端口 $($busy.LocalPort) 仍被 PID $($busy.OwningProcess) 占用"
}

if ($Tray) {
    $session = Join-Path $PSScriptRoot '.setup-state\tray'
    New-Item -ItemType Directory -Force -Path logs,$session | Out-Null
    # 第 1 字节由托盘持有，第 2 字节串行化并发的启动脚本。
    $lock = [IO.File]::Open("$session\owner.lock", 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
    foreach ($offset in 1,0) {
        $deadline = (Get-Date).AddSeconds(90)
        while ($true) {
            try { $lock.Lock($offset, 1); break }
            catch [IO.IOException] {
                if ($offset -eq 0) { [IO.File]::WriteAllText("$session\replace", '') }
                if ((Get-Date) -ge $deadline) { throw '等待本项目旧实例退出超时' }
                Start-Sleep -Milliseconds 200
            }
        }
    }
    Write-Host '检查旧实例及端口...'
    Clear-PreviousSession
    foreach ($name in 'collector.ready','server.ready','stop','update','replace') {
        [IO.File]::Delete("$session\$name")
    }
    Start-Transcript -Path logs\launcher.log -Append | Out-Null
}
$python = Ensure-Python
if ($Tray) { Sync-ProjectPython 'apps/server' }
Sync-ProjectPython 'apps/collector'

$ca = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'
if (-not (Test-Path -LiteralPath $ca)) {
    $mitm = Start-Process .\apps\collector\.venv\Scripts\mitmdump.exe -NoNewWindow -PassThru -ArgumentList '-q --set server=false'
    $deadline = (Get-Date).AddSeconds(45)
    while (-not $mitm.WaitForExit(250) -and -not (Test-Path -LiteralPath $ca) -and (Get-Date) -lt $deadline) {}
    if (-not $mitm.HasExited) { $mitm.Kill(); $mitm.WaitForExit() }
    if (-not (Test-Path -LiteralPath $ca)) { throw '生成证书失败' }
}
$thumb = (Get-PfxCertificate -FilePath $ca).Thumbprint
function Test-Trusted {
    (Test-Path "Cert:\LocalMachine\Root\$thumb") -or (Test-Path "Cert:\CurrentUser\Root\$thumb")
}
if (-not (Test-Trusted)) {
    Add-Type -AssemblyName System.Windows.Forms
    $prompt = "仅用于采集本机企业微信预约登录凭证。是否允许将 mitmproxy CA 安装到本机受信任的根证书？`n$ca`n指纹：$thumb"
    if ([Windows.Forms.MessageBox]::Show($prompt, '首次安装', 'YesNo', 'Question', 'Button2') -ne 'Yes') { throw '已取消证书安装' }
    $code = "import subprocess,sys;sys.exit(subprocess.call([r'$env:SystemRoot\System32\certutil.exe','-addstore','Root',sys.argv[1]],creationflags=subprocess.CREATE_NO_WINDOW))"
    $cert = Start-Process (Join-Path (Split-Path $python) 'pythonw.exe') -Verb RunAs -Wait -PassThru -ArgumentList "-I -c `"$code`" `"$ca`""
    if ($cert.ExitCode -ne 0 -or -not (Test-Trusted)) { throw 'CA 安装或指纹校验失败' }
}
if (-not $Tray) {
    & .\apps\collector\.venv\Scripts\python.exe -m collector.app
    exit $LASTEXITCODE
}

Stop-Transcript | Out-Null
Write-Host '正在启动托盘、Collector 和 Server...'
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
$lock.Unlock(0, 1)
$process = Start-Process $pythonw -WorkingDirectory $PSScriptRoot -ArgumentList "-I tray.pyw --port $Port" -PassThru
while (-not $process.WaitForExit(200)) {
    if (Test-Path -LiteralPath "$session\server.ready") { exit 0 }
}
if ($process.ExitCode -ne 0) {
    Get-Content -LiteralPath logs\launcher.log -Encoding UTF8 -Tail 15
    throw "托盘提前退出，退出码 $($process.ExitCode)"
}
