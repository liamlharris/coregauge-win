@echo off
rem ============================================================
rem  Rebuilds CoreGaugeAgent.exe from CoreGaugeAgent.spec.
rem  Run this after ANY change to agent.py (the exe bundles it).
rem  Output: dist\CoreGaugeAgent.exe
rem ============================================================
cd /d "%~dp0"
python -m PyInstaller --noconfirm CoreGaugeAgent.spec
if errorlevel 1 (
  echo.
  echo BUILD FAILED - see output above.
  pause
  exit /b 1
)
echo.
echo Built: %~dp0dist\CoreGaugeAgent.exe
echo (single file - copy it to a client PC and run it; first run
echo  adds the firewall rule via one UAC prompt and generates
echo  config.json with the token next to the exe)
pause