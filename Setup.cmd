@echo off
rem Gemini Web Bridge - setup otomatis. Klik ganda, atau: Setup.cmd -Check / -Force / -Firewall / -Uninstall
title Gemini Web Bridge Setup
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
set RC=%ERRORLEVEL%
if not "%GWB_NOPAUSE%"=="1" pause
exit /b %RC%
