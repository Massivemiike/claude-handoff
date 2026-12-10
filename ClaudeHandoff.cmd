@echo off
rem Double-click to open Claude Handoff. Arguments are passed through (try: ClaudeHandoff.cmd --list).
if not "%~1"=="" goto console
where pythonw >nul 2>nul && (start "" pythonw "%~dp0claude_handoff.py" & exit /b)
where pyw >nul 2>nul && (start "" pyw "%~dp0claude_handoff.py" & exit /b)
:console
where python >nul 2>nul && (python "%~dp0claude_handoff.py" %* & exit /b)
py -3 "%~dp0claude_handoff.py" %*
