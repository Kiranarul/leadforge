@echo off
rem Double-click to check unverified leads from this computer and save them to the private repo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0verify-local.ps1" %*
echo.
pause
