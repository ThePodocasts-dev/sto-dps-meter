@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 meter.py
) else (
  where python >nul 2>nul
  if errorlevel 1 (
    echo Python 3 was not found. Install it from https://www.python.org/downloads/
    echo ^(tick "Add python.exe to PATH"^), or use STOStreamerMeter.exe from the Releases page.
    pause
    exit /b 1
  )
  python meter.py
)
if errorlevel 1 pause
