' PC Media Remote - silent autostart (no console window)
' Automatically finds python and runs server.py from this folder.
' To enable autostart: put a shortcut of this file into the Startup folder.
Option Explicit
Dim ws, fso, here, scriptPath, pythonExe

Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' Folder containing this script
here = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = here & "\server.py"

' Pick a python interpreter: prefer "python", fall back to "py"
pythonExe = "python"
On Error Resume Next
ws.Run """" & pythonExe & """ --version", 0, True
If Err.Number <> 0 Then
    Err.Clear
    pythonExe = "py"
End If
On Error GoTo 0

ws.CurrentDirectory = here
' 0 = hide window, False = do not wait
ws.Run """" & pythonExe & """ """ & scriptPath & """", 0, False
