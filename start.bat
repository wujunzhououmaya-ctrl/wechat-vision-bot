@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_EXE="
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
) do (
    if not defined PY_EXE if exist %%P set "PY_EXE=%%~P"
)
if not defined PY_EXE (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        echo %%i | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PY_EXE set "PY_EXE=%%i"
    )
)
if not defined PY_EXE (
    echo [Error] Python 3.10+ not found. Please install Python from https://www.python.org/
    pause
    exit /b 1
)

set "OLLAMA_EXE="
for %%O in (
    "%LOCALAPPDATA%\Programs\Ollama\ollama.exe"
    "D:\Ollama\ollama.exe"
) do (
    if not defined OLLAMA_EXE if exist %%O set "OLLAMA_EXE=%%~O"
)
if not defined OLLAMA_EXE (
    for /f "delims=" %%i in ('where ollama 2^>nul') do (
        if not defined OLLAMA_EXE set "OLLAMA_EXE=%%i"
    )
)

if defined OLLAMA_EXE (
    tasklist /FI "IMAGENAME eq ollama.exe" 2>nul | find /I "ollama.exe" >nul
    if errorlevel 1 (
        echo Starting local Ollama vision server...
        set "OLLAMA_KEEP_ALIVE=60m"
        set "OLLAMA_FLASH_ATTENTION=1"
        set "OLLAMA_CONTEXT_LENGTH=2048"
        set "OLLAMA_HOST=127.0.0.1:11434"
        start "" /B "%OLLAMA_EXE%" serve >nul 2>&1
        timeout /t 2 /nobreak >nul
    )
)

echo ============================================================
echo   WeChat Vision Bot - Windows Personal WeChat AI Auto-Chat
echo   Web Console: http://127.0.0.1:8765
echo   Failsafe: Move mouse to top-left corner (0,0) to abort!
echo ============================================================
echo.

start "" cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8765"
"%PY_EXE%" -m app.main
pause
