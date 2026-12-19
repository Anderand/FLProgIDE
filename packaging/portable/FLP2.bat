@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
if not exist "%~dp0check-startup.ps1" goto startup_fallback
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0check-startup.ps1"
if "%errorlevel%"=="10" exit /b 1
if errorlevel 1 goto startup_fallback
"%~dp0runtime\python.exe" -I -B -X utf8 "%~dp0src\editor\flprog_bridge.py" --incoming-dir "%~dp0project" %*
set "FLP2_RESULT=%errorlevel%"
if not "%FLP2_RESULT%"=="0" pause
exit /b %FLP2_RESULT%
:startup_fallback
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "Add-Type -AssemblyName System.Windows.Forms; [void][System.Windows.Forms.MessageBox]::Show('Startup check unavailable. Extract the complete FLProg IDE ZIP into a new folder.','FLProg IDE','OK','Error')"
if not errorlevel 1 exit /b 1
echo FLProg IDE startup check unavailable. Extract the complete portable ZIP into a new folder.
pause
exit /b 1
