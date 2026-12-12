@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
start "FLProg IDE" "%~dp0runtime\pythonw.exe" -I -X utf8 "%~dp0src\editor\launcher.py" %*
exit /b %errorlevel%
