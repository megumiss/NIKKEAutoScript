@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

fltmc >nul 2>&1
if errorlevel 1 (
    echo NKAS 需要管理员权限，正在请求提权……
    powershell.exe -NoProfile -Command "Start-Process -FilePath $env:ComSpec -ArgumentList '/c ""%~f0""' -Verb RunAs"
    if errorlevel 1 (
        echo [错误] 未获得管理员权限，启动已取消。
        pause
        exit /b 1
    )
    exit /b 0
)

if /i "%~1"=="--worker" goto :WORKER_READY
set "WORKER_BAT=%TEMP%\nkas_start_%RANDOM%%RANDOM%.bat"
copy /y "%~f0" "%WORKER_BAT%" >nul
if errorlevel 1 (
    echo [错误] 无法创建临时启动脚本。
    pause
    exit /b 1
)
call "%WORKER_BAT%" --worker "%CD%"
set "EXIT_CODE=%ERRORLEVEL%"
del /q "%WORKER_BAT%" >nul 2>nul
exit /b %EXIT_CODE%

:WORKER_READY
cd /d "%~2"

set "PYTHON_EXE=%CD%\toolkit\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=%CD%\.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        set "PYTHON_EXE=%%P"
        goto :PYTHON_FOUND
    )
)
:PYTHON_FOUND
if not exist "%PYTHON_EXE%" (
    echo [错误] 未找到 Python，请检查部署配置或创建 .venv 环境。
    pause
    exit /b 1
)

set "BOOTSTRAP_PYTHON=%PYTHON_EXE%"
set "SETTINGS_TMP=%TEMP%\nkas_headless_%RANDOM%%RANDOM%.tmp"
"%BOOTSTRAP_PYTHON%" -c "from deploy.utils import poor_yaml_read; print(poor_yaml_read('config/deploy.yaml').get('PythonExecutable') or './toolkit/python.exe')" >"%SETTINGS_TMP%"
if errorlevel 1 goto :SETTINGS_ERROR
set /p CONFIGURED_PYTHON=<"%SETTINGS_TMP%"
set "PYTHON_EXE=%CONFIGURED_PYTHON%"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=%BOOTSTRAP_PYTHON%"

"%PYTHON_EXE%" -c "from deploy.utils import poor_yaml_read; s=poor_yaml_read('config/deploy.yaml'); print(s.get('WebuiHost') or '0.0.0.0', s.get('WebuiPort') or 12271)" >"%SETTINGS_TMP%"
if errorlevel 1 goto :SETTINGS_ERROR
for /f "usebackq tokens=1,2" %%A in ("%SETTINGS_TMP%") do (
    set "WEBUI_HOST=%%A"
    set "WEBUI_PORT=%%B"
)
del /q "%SETTINGS_TMP%" >nul 2>nul
set "CONNECT_HOST=%WEBUI_HOST%"
if "%WEBUI_HOST%"=="0.0.0.0" set "CONNECT_HOST=127.0.0.1"
if "%WEBUI_HOST%"=="::" set "CONNECT_HOST=::1"
if "%WEBUI_HOST%"=="::0" set "CONNECT_HOST=::1"
if "%WEBUI_HOST%"=="0:0:0:0:0:0:0:0" set "CONNECT_HOST=::1"
set "URL_HOST=%CONNECT_HOST%"
echo %CONNECT_HOST%| findstr /r /c:":" >nul && set "URL_HOST=[%CONNECT_HOST%]"
set "BASE_URL=http://%URL_HOST%:%WEBUI_PORT%"
set "STATUS_URL=%BASE_URL%/api/system/status"
set "WEBUI_URL=%BASE_URL%/app/"

powershell.exe -NoProfile -Command "try { $s = Invoke-RestMethod -Uri '%STATUS_URL%' -TimeoutSec 1; if ($s.api_version -eq 2 -and $s.capabilities.spa) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
    echo NKAS 后端已在运行。
    start "" "%WEBUI_URL%"
    exit /b 0
)

set "NKAS_LAUNCH_METHOD=bat"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8:replace"
set "PYTHONUNBUFFERED=1"
echo 正在检查源码更新和依赖……
"%PYTHON_EXE%" -m deploy.starter --prepare
if errorlevel 1 (
    echo [错误] 启动准备失败，请检查上方日志。
    pause
    exit /b 1
)

powershell.exe -NoProfile -Command "try { $s = Invoke-RestMethod -Uri '%STATUS_URL%' -TimeoutSec 1; if ($s.api_version -eq 2 -and $s.capabilities.spa) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
    echo NKAS 后端已在运行。
    start "" "%WEBUI_URL%"
    exit /b 0
)

if not exist "log" mkdir "log"
set "STDOUT_LOG=%CD%\log\headless_stdout.log"
set "STDERR_LOG=%CD%\log\headless_stderr.log"
echo 正在后台启动 NKAS 后端……
start "NKAS" /b "%PYTHON_EXE%" -u gui.py --host "%WEBUI_HOST%" --port "%WEBUI_PORT%" >"%STDOUT_LOG%" 2>"%STDERR_LOG%"

for /l %%I in (1,1,60) do (
    powershell.exe -NoProfile -Command "try { $s = Invoke-RestMethod -Uri '%STATUS_URL%' -TimeoutSec 1; if ($s.api_version -eq 2 -and $s.capabilities.spa) { exit 0 } } catch {}; exit 1"
    if not errorlevel 1 goto :READY
    "%SystemRoot%\System32\timeout.exe" /t 1 /nobreak >nul
)
echo [错误] 等待 NKAS 后端就绪超时，请检查日志：
echo %STDOUT_LOG%
echo %STDERR_LOG%
pause
exit /b 1

:READY
echo NKAS 后端已就绪，正在打开 Web UI：%WEBUI_URL%
echo 日志：%STDOUT_LOG%
start "" "%WEBUI_URL%"
exit /b 0

:SETTINGS_ERROR
del /q "%SETTINGS_TMP%" >nul 2>nul
echo [错误] 无法读取部署配置，请检查 config\deploy.yaml 和 Python 环境。
pause
exit /b 1
