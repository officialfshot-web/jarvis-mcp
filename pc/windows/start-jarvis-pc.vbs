' Starts the Jarvis PC agent and its SSH tunnel hidden, at logon (placed in the Startup folder).
Set sh = CreateObject("WScript.Shell")
d = sh.ExpandEnvironmentStrings("%USERPROFILE%\.jarvis\")
sh.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & d & "agent.ps1""", 0, False
sh.Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & d & "tunnel.ps1""", 0, False
