@echo off
rem Starts the Sales Engine on this PC and opens its dashboard. Double-click this file.
rem Options, from a Command Prompt or PowerShell window in this folder: .\"Start Sales Engine.cmd" -Port 8010
rem Other options: -NoBrowser, -AllowDashboard https://my-project.pages.dev
setlocal
title Sales Engine
if not exist "%~dp0scripts\windows\start.ps1" goto :not_unzipped
set "WSE_POWERSHELL=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%WSE_POWERSHELL%" set "WSE_POWERSHELL=powershell"
"%WSE_POWERSHELL%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\start.ps1" %*
if errorlevel 1 goto :failed
endlocal
exit /b 0

:not_unzipped
echo.
echo This file must stay inside the unzipped Sales Engine folder.
echo Right-click the downloaded zip file, choose "Extract All", open the extracted folder
echo and double-click "Start Sales Engine" there.
echo.
pause
endlocal
exit /b 1

:failed
echo.
echo The Sales Engine did not start, or it stopped with a problem. Read the messages above.
echo.
pause
endlocal
exit /b 1
