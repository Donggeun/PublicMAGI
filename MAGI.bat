@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

rem Python 3 실행기 찾기 (py -3 -> python -> python3)
set "PY="
where py >nul 2>&1
if %ERRORLEVEL%==0 (
    py -3 -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
    if !ERRORLEVEL!==0 set "PY=py -3"
)
if not defined PY (
    where python >nul 2>&1
    if !ERRORLEVEL!==0 (
        python -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
        if !ERRORLEVEL!==0 set "PY=python"
    )
)
if not defined PY (
    where python3 >nul 2>&1
    if !ERRORLEVEL!==0 (
        python3 -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
        if !ERRORLEVEL!==0 set "PY=python3"
    )
)
if not defined PY (
    echo [오류] Python 3.9 이상을 찾을 수 없습니다. https://www.python.org/downloads/ 에서 설치해 주세요.
    pause
    exit /b 1
)

rem config.json / config.local.json에서 포트 읽기
set "PORT=8765"
for /f "usebackq delims=" %%P in (`%PY% -c "import json,os; c=json.load(open('config.json',encoding='utf-8')); os.path.exists('config.local.json') and c.update(json.load(open('config.local.json',encoding='utf-8'))); print(c.get('port',8765))" 2^>nul`) do set "PORT=%%P"

rem 허브가 뜨면 브라우저를 자동으로 열기
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 500; try { Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:%PORT%/' -TimeoutSec 1 | Out-Null; Start-Process 'http://127.0.0.1:%PORT%/'; break } catch {} }"

set "PYTHONUTF8=1"
%PY% server\magi.py
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" (
    echo.
    echo MAGI 허브가 오류로 종료되었습니다 (종료 코드 %CODE%).
    pause
)
exit /b %CODE%
