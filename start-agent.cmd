@echo off
rem Starts the LeadForge PC agent so the dashboard can run email checks on this PC.
rem Leave this window open. Close it (or Ctrl+C) to stop the agent.
title LeadForge PC agent
cd /d "%~dp0"
set "PY=%~dp0..\.venv-leadforge\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u agent.py
pause
