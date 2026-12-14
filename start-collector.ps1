# 独立采集端或单机托盘共用的准备步骤。
param([switch]$PrepareOnly, [int]$Port = 8000)
if ($PrepareOnly) { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) }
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
        $tray = $item.Name -eq 'powershell.exe' -and $cmd -match "^`"?$exe`"? -NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File `"?$root\\start-server\.ps1`"?( |$)"
        $service = $image -match "^$root\\apps\\(collector|server)\\\.venv\\Scripts\\python\.exe$" -and $cmd -match "^`"?$exe`"? -m $($Matches[1])\.app( |$)"
        $mitm = $image -eq "$PSScriptRoot\apps\collector\.venv\Scripts\mitmdump.exe" -and $cmd -match " --mode local:WXWorkWeb.exe "
        if ($service -or $mitm -or $owned.ContainsKey($item.ParentProcessId)) {
            $owned[$item.ProcessId] = $true
        } elseif (-not $tray) { continue }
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

if ($PrepareOnly) { Clear-PreviousSession }
$python = Ensure-Python
if ($PrepareOnly) { Sync-ProjectPython 'apps/server' }
Sync-ProjectPython 'apps/collector'

$ca = Join-Path $env:USERPROFILE '.mitmproxy\mitmproxy-ca-cert.cer'
if (-not (Test-Path -LiteralPath $ca)) {
    Invoke-Tool (Join-Path $PSScriptRoot 'apps\collector\.venv\Scripts\mitmdump.exe') '-q --set server=false' $ca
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
if (-not $PrepareOnly) {
    & .\apps\collector\.venv\Scripts\python.exe -m collector.app
    exit $LASTEXITCODE
}
