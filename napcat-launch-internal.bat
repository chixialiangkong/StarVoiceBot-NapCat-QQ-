@echo off
chcp 65001 >nul
setlocal
set "NAPCAT_DIR=%~dp0NapCat.Shell"
set "QQ_PATH=C:\Program Files\Tencent\QQNT\QQ.exe"
set "NAPCAT_PATCH_PACKAGE=%NAPCAT_DIR%\qqnt.json"
set "NAPCAT_LOAD_PATH=%NAPCAT_DIR%\loadNapCat.js"
set "NAPCAT_INJECT_PATH=%NAPCAT_DIR%\NapCatWinBootHook.dll"
set "NAPCAT_LAUNCHER_PATH=%NAPCAT_DIR%\NapCatWinBootMain.exe"
set "NAPCAT_MAIN_PATH=%NAPCAT_DIR%\napcat.mjs"

if not exist "%QQ_PATH%" (
  echo [ERROR] QQNT not found at %QQ_PATH%
  exit /b 1
)
if not exist "%NAPCAT_LAUNCHER_PATH%" (
  echo [ERROR] NapCat launcher not found
  exit /b 1
)

set "NAPCAT_MAIN_PATH=%NAPCAT_MAIN_PATH:\=/%"
>"%NAPCAT_LOAD_PATH%" echo (async () =^> {await import("file:///%NAPCAT_MAIN_PATH%")})()

echo ============================================================
echo  NapCat launcher started %DATE% %TIME%
echo  QQ     : %QQ_PATH%
echo  Inject : %NAPCAT_INJECT_PATH%
echo  WebUI  : http://127.0.0.1:6099/webui
echo  QR     : %NAPCAT_DIR%\cache\qrcode.png
echo ============================================================
"%NAPCAT_LAUNCHER_PATH%" "%QQ_PATH%" "%NAPCAT_INJECT_PATH%" %*
echo [NapCat launcher exited with code %ERRORLEVEL%]
exit /b 0
