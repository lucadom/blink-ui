@echo off
rem Avvia Blink Web e apre il browser. Chiudi questa finestra per fermarlo.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3.12 -m venv .venv
  .venv\Scripts\python.exe -m pip install -r requirements.txt
)
.venv\Scripts\python.exe server.py --open %*
