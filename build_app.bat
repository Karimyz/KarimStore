@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt
if errorlevel 1 exit /b %errorlevel%
python -m PyInstaller --noconfirm --clean --onefile --windowed --collect-all barcode --name KarimStore store_gui.py
if errorlevel 1 exit /b %errorlevel%
echo.
echo Application created at: dist\KarimStore.exe
pause
