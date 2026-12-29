' Hidden launcher for GPU Arbiter.
' Called by the Startup folder shortcut AND by start.bat (double-click, no args).
' Run with wscript.exe: no console window, no flash.
' Service logs: <repo>\logs\arbiter.out.log / arbiter.err.log
' Pure ASCII on purpose: wscript reads .vbs as ANSI unless a BOM is present.
Option Explicit

Dim shell, fso, root, ps1, cmd
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' This file lives in <repo>\scripts\, so two levels up is the repo root.
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
ps1 = root & "\scripts\start-arbiter.ps1"

If Not fso.FileExists(ps1) Then
    WScript.Quit 1
End If

cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & ps1 & """"
' 0 = hidden window, False = do not wait
shell.Run cmd, 0, False
