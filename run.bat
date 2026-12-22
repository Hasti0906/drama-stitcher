@echo off
title Drama Stitcher
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Please run setup first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m drama_stitcher %*
if errorlevel 1 (
    echo.
    pause
)
