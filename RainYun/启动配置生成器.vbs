' Run builder\scan-plugins.ps1 hidden (scan plugin cards, then open the config generator in default browser)
Dim fso, shell, scriptDir
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.Run "powershell -NoProfile -ExecutionPolicy Bypass -File """ & scriptDir & "\builder\scan-plugins.ps1""", 0, False
