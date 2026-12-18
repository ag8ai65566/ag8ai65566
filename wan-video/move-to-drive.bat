@echo off
REM Double-click me to move this whole folder to drive E: (for when C: is full).
REM Another drive:   move-to-drive.bat -Drive D
REM Another folder:  move-to-drive.bat -Target "E:\AI\wan-video"
REM Plain ASCII on purpose (see install.bat); move-to-drive.ps1 does the talking.
REM It runs from %TEMP% so that this window does not hold the folder it moves.
chcp 65001 >nul
title Move to another drive
set "HERE=%~dp0"
cd /d "%TEMP%"
echo.
echo  Close the app, ComfyUI and WanGP windows first.
echo  Nothing is deleted until every file is copied, checked, and you press Y.
echo.
REM One line on purpose: cmd.exe re-reads a batch file after every line, and
REM once the move is done the folder this file was in may be gone.
powershell -NoProfile -ExecutionPolicy Bypass -File "%HERE%move-to-drive.ps1" %* & echo. & pause
