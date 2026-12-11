@echo off
REM Builds dist\STOStreamerMeter.exe in a clean virtual environment (maintainers only).
cd /d "%~dp0"
if exist .buildenv rmdir /s /q .buildenv
py -3 -m venv .buildenv || goto :fail
call .buildenv\Scripts\activate.bat
python -m pip install --quiet pyinstaller || goto :fail
python -m PyInstaller --onefile --name STOStreamerMeter --add-data "web;web" --noconfirm --log-level WARN meter.py || goto :fail
echo.
echo Built: dist\STOStreamerMeter.exe
exit /b 0
:fail
echo Build failed.
exit /b 1
