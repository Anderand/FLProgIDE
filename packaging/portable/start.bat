@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "FLP2_TARGET=%~1"
if not "%FLP2_TARGET%"=="" if "%FLP2_TARGET:~-1%"=="\" set "FLP2_TARGET=%FLP2_TARGET:~0,-1%"
if not "%FLP2_TARGET%"=="" (
    if exist "%FLP2_TARGET%\" set "FLP2_TARGET=%FLP2_TARGET%\."
    "%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0src\editor\flprog_bridge.py" --flprog-menu --incoming-dir "%APPDATA%\flprog\ide\handoff" "%FLP2_TARGET%"
) else (
    "%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0src\editor\flprog_bridge.py" --flprog-menu --incoming-dir "%APPDATA%\flprog\ide\handoff"
)
set "FLP2_RESULT=%errorlevel%"
if not "%FLP2_RESULT%"=="0" pause
exit /b %FLP2_RESULT%
