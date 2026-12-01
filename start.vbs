Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & root & "\start.ps1"""
Set sh = CreateObject("Wscript.Shell")
sh.Run cmd, 0, False
