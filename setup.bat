@echo off
chcp 65001 >nul
setlocal

echo ==============================================
echo   Star Voice Bot - environment setup
echo ==============================================
echo.

REM ---- 1. Check Python ----
python --version >nul 2>&1
if errorlevel 1 (
    echo [X] Python not found. Please install Python 3.10+ first:
    echo     https://www.python.org/downloads/
    echo     Remember to check "Add Python to PATH" during install.
    goto :fail
)
for /f "tokens=2" %%v in ('python --version 2^>^&1') do echo [OK] Python %%v found

REM ---- 2. Install dependencies ----
echo.
echo Installing dependencies (requests, websocket-client) ...
python -m pip install -q requests websocket-client
if errorlevel 1 (
    echo [X] pip install failed. Check your network and try again,
    echo     or run manually:  python -m pip install requests websocket-client
    goto :fail
)
echo [OK] dependencies installed

REM ---- 3. Check NapCat ----
echo.
if exist "NapCat.Shell\napcat.mjs" (
    echo [OK] NapCat.Shell found
) else (
    echo [!] NapCat.Shell NOT found - the bot needs it to talk to QQ.
    echo.
    echo     1. Open:  https://github.com/NapNeko/NapCatQQ/releases
    echo     2. Download the latest  NapCat.Shell.zip
    echo     3. Unzip it into this folder so the path looks like:
    echo            NapCat.Shell\napcat.mjs
    echo     You can skip this if you only want to look at the panel.
)

REM ---- 4. Done ----
echo.
echo ==============================================
echo   Setup finished. Start the bot with:
echo       python app.py
echo ==============================================
goto :eof

:fail
echo.
echo Setup FAILED. Fix the problems above and run setup.bat again.
exit /b 1
