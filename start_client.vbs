Option Explicit
Dim fso, shell, baseDir, pyCmd, scriptPath
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = baseDir & "\client_agent.py"

' 优先使用 pythonw 无黑框运行，若不可用则回退 python 隐藏窗口
pyCmd = "pythonw """ & scriptPath & """ --quiet"
On Error Resume Next
shell.Run pyCmd, 0, False
If Err.Number <> 0 Then
    Err.Clear
    shell.Run "python """ & scriptPath & """ --quiet", 0, False
End If
On Error GoTo 0
