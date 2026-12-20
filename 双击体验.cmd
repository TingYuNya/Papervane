@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
where py >nul 2>&1
if errorlevel 1 (
    python -X utf8 scripts\start_demo.py
) else (
    py -3.12 -X utf8 scripts\start_demo.py
)
if errorlevel 1 pause
endlocal
