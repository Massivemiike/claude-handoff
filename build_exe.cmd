@echo off
rem Rebuilds ClaudeHandoff.exe from claude_handoff.py. Needs Python and an internet connection the first time.
setlocal
cd /d "%~dp0"
set "ENV=%TEMP%\claude-handoff-buildenv"
if not exist "%ENV%\Scripts\python.exe" (
    python -m venv "%ENV%" || exit /b 1
    "%ENV%\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check pyinstaller || exit /b 1
)
"%ENV%\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed --name ClaudeHandoff ^
    --icon "%~dp0claude-handoff.ico" --version-file "%~dp0version_info.txt" --noupx --exclude-module PIL ^
    --distpath "%~dp0." --workpath "%TEMP%\claude-handoff-build" --specpath "%TEMP%\claude-handoff-build" ^
    "%~dp0claude_handoff.py" || exit /b 1
echo.
echo Built "%~dp0ClaudeHandoff.exe"
