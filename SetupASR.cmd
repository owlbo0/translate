@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run Setup.cmd first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m pip install "vosk>=0.3.45,<0.4"
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" setup_asr.py
pause
