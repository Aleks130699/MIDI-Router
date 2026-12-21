@echo off
REM Builds dist\MidiRouter.exe (needs Python 3.11+ on PATH)
python -m pip install -r requirements.txt pyinstaller || exit /b 1
python -m PyInstaller MidiRouter.spec --noconfirm --clean || exit /b 1
echo.
echo Done: dist\MidiRouter.exe
