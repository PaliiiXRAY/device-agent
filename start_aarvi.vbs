' Aarvi — silent autostart launcher (no console window).
' Started from the Startup folder at Windows login.
Set sh = CreateObject("WScript.Shell")
proj = "C:\Users\palla\.zcode\workspace\default\device-agent"
sh.CurrentDirectory = proj
sh.Environment("Process")("PYTHONUTF8") = "1"
sh.Run """" & proj & "\.venv\Scripts\pythonw.exe"" runner.py", 0, False
