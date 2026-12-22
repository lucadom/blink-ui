@echo off
rem Avvia Blink Web e apre il browser. Chiudi questa finestra per fermarlo.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3.12 -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -c "import blink_backend, fastapi, uvicorn, webauthn" >nul 2>&1
if errorlevel 1 (
  .venv\Scripts\python.exe -m pip install -r requirements.txt || exit /b 1
)
.venv\Scripts\python.exe server.py --open %*
