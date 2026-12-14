@echo off
cd /d "%~dp0"
set "APP=%~dp0dist\GoStudio\GoStudio.exe"
if exist "%APP%" (
    start "" "%APP%"
    exit /b 0
)
echo GoStudio.exe is missing. Build it with: python build_desktop.py
pause
exit /b 1
