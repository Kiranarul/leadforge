@echo off
rem Starts a separate Chrome window for the LeadForge browser collectors (leadforge.py --collect).
rem It uses its own profile folder, so your everyday Chrome is untouched. Sign in to Apollo and
rem ContactOut in this window once; the sign-ins are kept for later runs. Leave the window open
rem (behind other windows is fine) while the PC agent runs. The DevTools port listens on this PC only.
rem The dashboard's Browser page starts it through the PC agent and shows it live.
setlocal
set "PROFILE=%LOCALAPPDATA%\LeadForge\collector-chrome"
set "PORT=9222"
if not "%LEADFORGE_CDP_PORT%"=="" set "PORT=%LEADFORGE_CDP_PORT%"
set "CHROME="
for %%P in ("%ProgramFiles%\Google\Chrome\Application\chrome.exe" "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe") do (
  if not defined CHROME if exist "%%~P" set "CHROME=%%~P"
)
if not defined CHROME (
  echo Google Chrome was not found. Install it, or edit this file to point at chrome.exe.
  exit /b 1
)
if not exist "%PROFILE%" mkdir "%PROFILE%"
start "" "%CHROME%" --remote-debugging-port=%PORT% --remote-debugging-address=127.0.0.1 --user-data-dir="%PROFILE%" --no-first-run --no-default-browser-check --disable-backgrounding-occluded-windows --disable-renderer-backgrounding "https://app.apollo.io/#/login" "https://contactout.com/login"
echo Collector Chrome started (profile: %PROFILE%, port %PORT%). Sign in to Apollo and ContactOut there.
