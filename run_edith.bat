@echo off
title EDITH Local Assistant
cd /d "%~dp0"
if exist "dist\EDITH\EDITH.exe" (
    start "" "dist\EDITH\EDITH.exe"
) else if exist "dist\EDITH.exe" (
    start "" "dist\EDITH.exe"
) else (
    where pythonw >nul 2>nul
    if %errorlevel%==0 (
        start "" pythonw edith.py
    ) else (
        start "" python edith.py
    )
)
exit
