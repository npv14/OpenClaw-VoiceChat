$Desktop    = [Environment]::GetFolderPath('Desktop')
$WshShell   = New-Object -ComObject WScript.Shell
$Shortcut   = $WshShell.CreateShortcut("$Desktop\OpenClaw Voice Chat.lnk")
$Shortcut.TargetPath       = "C:\Users\vuphu\AppData\Local\Programs\Python\Python312\pythonw.exe"
$Shortcut.Arguments        = "`"$PSScriptRoot\app.py`""
$Shortcut.WorkingDirectory = $PSScriptRoot
$Shortcut.WindowStyle      = 1
$Shortcut.Description      = "OpenClaw Voice Chat Professional Edition"
$Shortcut.Save()
Write-Host "Shortcut created at: $Desktop\OpenClaw Voice Chat.lnk" -ForegroundColor Green
