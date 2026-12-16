' Start video-extract GUI without console window.
' All paths are resolved relative to this script, so the project folder can live anywhere.
Dim fso, ws, here, pyw, app
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = here & "\venv\Scripts\pythonw.exe"
app = here & "\app.py"
ws.CurrentDirectory = here
ws.Run """" & pyw & """ """ & app & """", 1, False
