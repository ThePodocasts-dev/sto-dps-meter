@echo off
cd /d "%~dp0"
py -3 -m venv .buildenv || goto :fail
call .buildenv\Scripts\activate.bat
python -m pip install --quiet pyinstaller -r requirements.txt || goto :fail
python -m PyInstaller --onefile --name STOStreamerMeter --add-data "web;web" --hidden-import chrome_main --hidden-import chrome_ui --hidden-import chrome_data --hidden-import chrome_render --noconfirm --log-level WARN meter.py || goto :fail
echo Built: dist\STOStreamerMeter.exe
exit /b 0
:fail
exit /b 1
