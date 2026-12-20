@echo off
cd /d "%~dp0"
title YT Shorts 2K Studio - Control Panel
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8787 " ^| findstr "LISTENING"') do (
  taskkill /F /PID %%a >nul 2>&1
)
python scripts\dashboard_server.py
pause
