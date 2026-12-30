@echo off
setlocal
cd /d "%~dp0.."
if not exist "build" mkdir "build"
py -3 "scripts\local_weekly_update.py" --repo Bravotrooper/ludusavi-augmented-manifest >> "build\local-weekly.log" 2>&1
exit /b %ERRORLEVEL%
