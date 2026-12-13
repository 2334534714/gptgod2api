@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "NO_START=0"
set "WITH_DEV=0"
set "RECREATE=0"

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--no-start" set "NO_START=1"
if /i "%~1"=="--dev" set "WITH_DEV=1"
if /i "%~1"=="--recreate" set "RECREATE=1"
shift
goto :parse_args

:args_done
echo [GPTGodPool] Detecting local Python 3.11...
set "PY311="

where py >nul 2>&1
if not errorlevel 1 (
    for /f "usebackq delims=" %%E in (`py -3.11 -c "import sys; print(sys.executable if sys.version_info[:2] == (3, 11) else '')" 2^>nul`) do (
        if not defined PY311 if exist "%%~E" set "PY311=%%~E"
    )
)
if defined PY311 goto :found_py

for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%ProgramFiles%\Python311\python.exe"
    "%ProgramFiles(x86)%\Python311\python.exe"
    "C:\Python311\python.exe"
) do (
    if exist "%%~P" (
        call :check_py311 "%%~P"
        if defined PY311 goto :found_py
    )
)

for %%C in (python3.11 python) do (
    where %%C >nul 2>&1
    if not errorlevel 1 (
        for /f "usebackq delims=" %%E in (`%%C -c "import sys; print(sys.executable if sys.version_info[:2] == (3, 11) else '')" 2^>nul`) do (
            if not defined PY311 if exist "%%~E" set "PY311=%%~E"
        )
        if defined PY311 goto :found_py
    )
)

echo [ERROR] Python 3.11 was not found on this machine.
echo [ERROR] Please install Python 3.11 (https://www.python.org/downloads/release/python-3119/) and retry.
exit /b 1

:check_py311
"%~1" -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 set "PY311=%~1"
exit /b 0

:found_py
echo [GPTGodPool] Found Python 3.11: %PY311%

set "VENV_DIR=%~dp0.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"

if "%RECREATE%"=="1" (
    if exist "%VENV_DIR%" (
        echo [GPTGodPool] Recreating .venv...
        rmdir /s /q "%VENV_DIR%"
    )
)

if not exist "%VENV_PYTHON%" (
    echo [GPTGodPool] Creating virtual environment .venv with Python 3.11...
    "%PY311%" -m venv "%VENV_DIR%" || exit /b 1
) else (
    "%VENV_PYTHON%" -c "import sys; print('[GPTGodPool] Reusing existing .venv Python', sys.version.split()[0])"
)

echo [GPTGodPool] Upgrading pip and installing dependencies...
"%VENV_PYTHON%" -m pip install -U pip || exit /b 1
if "%WITH_DEV%"=="1" (
    "%VENV_PYTHON%" -m pip install --prefer-binary -e ".[dev]" || exit /b 1
) else (
    "%VENV_PYTHON%" -m pip install --prefer-binary -e . || exit /b 1
)

if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" (
        copy /y "%~dp0.env.example" "%~dp0.env" >nul
        echo [GPTGodPool] Created .env from .env.example.
    )
)

echo [GPTGodPool] Deployment complete!
echo [GPTGodPool] WebUI: http://127.0.0.1:8048  (Admin key: data\admin.key)
if "%NO_START%"=="1" exit /b 0

echo [GPTGodPool] Starting service...
"%VENV_PYTHON%" -m gptgodpool
exit /b %ERRORLEVEL%
