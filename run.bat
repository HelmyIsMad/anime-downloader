@echo off
cd /d "%~dp0"
title Anime Downloader Server

if not exist ".venv\Scripts\uvicorn.exe" (
    echo [ERROR] Virtual environment not found at .venv\Scripts\uvicorn.exe
    pause
    exit /b 1
)

echo Starting Anime Downloader at http://127.0.0.1:8000 ...
start "" http://127.0.0.1:8000
".venv\Scripts\uvicorn.exe" app:app --reload --port 8000

if errorlevel 1 (
    echo.
    echo Server exited with an error.
    pause
)
