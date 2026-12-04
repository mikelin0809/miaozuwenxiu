@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto check
python -m venv .venv
if errorlevel 1 goto failed
:check
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, PIL, dotenv" >nul 2>nul
if not errorlevel 1 goto init
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
:init
".venv\Scripts\python.exe" manage.py init
if errorlevel 1 goto failed
echo Open http://127.0.0.1:8765 in your browser.
".venv\Scripts\python.exe" server.py %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo Startup failed. See the message above.
pause
exit /b 1
