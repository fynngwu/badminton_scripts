Option Explicit
Dim fs, shell, root, cache, python, wmi, opt, pid, cmd, quote
Set fs = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fs.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
quote = Chr(34)
cache = root & "\.setup-state\pythonw.txt"
Function Interpreter()
    Interpreter = ""
    If fs.FileExists(cache) Then Interpreter = Trim(fs.OpenTextFile(cache, 1, False, -1).ReadAll)
End Function
python = Interpreter()
If Not fs.FileExists(python) Then
    ' Bootstrap only: Python is not available yet. CREATE_NO_WINDOW, not SW_HIDE.
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    Set opt = wmi.Get("Win32_ProcessStartup").SpawnInstance_
    opt.CreateFlags = &H8000000
    cmd = quote & shell.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe" & quote & _
        " -NoProfile -NonInteractive -ExecutionPolicy Bypass -File scripts\ensure-python.ps1 -Bootstrap"
    If wmi.Get("Win32_Process").Create(cmd, root, opt, pid) <> 0 Then Err.Raise 5, , "Cannot start Python setup"
    Do While wmi.ExecQuery("SELECT ProcessId FROM Win32_Process WHERE ProcessId=" & pid).Count > 0
        WScript.Sleep 300
    Loop
    python = Interpreter()
    If Not fs.FileExists(python) Then Err.Raise 5, , "Python setup failed. See logs\launcher.log"
End If
cmd = quote & python & quote & " -I " & quote & root & "\tray.pyw" & quote
If WScript.Arguments.Count = 2 Then
    If WScript.Arguments(0) = "--port" Then cmd = cmd & " --port " & CLng(WScript.Arguments(1))
End If
shell.Run cmd, 1, False
