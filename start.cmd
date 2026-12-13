@echo off
setlocal
cd /d "%~dp0"
set "TASK_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%TASK_PYTHON%" (
    call "%~dp0deploy.cmd" --no-start || exit /b 1
)
"%TASK_PYTHON%" -m gptgodpool
exit /b %ERRORLEVEL%
