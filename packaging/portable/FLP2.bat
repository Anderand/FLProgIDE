@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0src\editor\flprog_bridge.py" --incoming-dir "%~dp0project" %*
set "FLP2_RESULT=%errorlevel%"
if not "%FLP2_RESULT%"=="0" pause
exit /b %FLP2_RESULT%
