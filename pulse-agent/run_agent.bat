@echo off
rem Pulse Windows Agent launcher — keep this window open while using the app.
cd /d C:\CoreGauge\agent
python agent.py
if errorlevel 1 (
  echo.
  echo Agent exited with an error. Is psutil installed? Try: pip install psutil
  pause
)