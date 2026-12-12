@echo off
set "exe=%~dp0.venv\Scripts\massive-match.exe"
if not exist "%exe%" (
    echo Run setup.cmd first.
    exit /b 1
)
if "%~1"=="" (
    "%exe%" --help
    pause
    exit /b 0
)
"%exe%" %*
