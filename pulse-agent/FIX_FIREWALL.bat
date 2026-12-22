@echo off
rem ============================================================
rem  Pulse Agent - one-time admin setup
rem   1. Firewall rule: lets other devices on your LAN (your
rem      iPhone / the Mac's simulator) reach the agent on 8770.
rem      THIS is the only thing you strictly need admin for.
rem   2. (Optional, belt-and-suspenders) Logon task that starts the
rem      supervisor. Logon autostart is ALREADY installed without admin
rem      via Startup\PulseAgent.vbs - duplicates are safe (the
rem      supervisor stands by while another instance serves :8770).
rem
rem  USAGE: right-click this file -> "Run as administrator"
rem  Safe to run more than once (both steps are idempotent).
rem ============================================================

net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo  This script needs administrator rights.
  echo  Right-click it and choose "Run as administrator".
  echo.
  pause
  exit /b 1
)

echo [1/2] Adding firewall rule for the Pulse agent...
netsh advfirewall firewall delete rule name="Pulse Agent (8770)" >nul 2>&1
netsh advfirewall firewall add rule name="Pulse Agent (8770)" dir=in action=allow protocol=TCP localport=8770
rem Lets the phone app find this PC by itself (mDNS), same network only.
netsh advfirewall firewall delete rule name="Pulse Agent discovery" >nul 2>&1
netsh advfirewall firewall add rule name="Pulse Agent discovery" dir=in action=allow protocol=UDP localport=5353 remoteip=localsubnet

echo [2/2] Registering the logon task (PulseAgentSupervisor, optional)...
echo       (Startup\PulseAgent.vbs already autostarts the agent at logon -
echo        no admin needed; this task is a redundant backup. Both firing
echo        is safe: the second supervisor stands by while :8770 serves.)
set "PYW=%LOCALAPPDATA%\Programs\Python\Python314\pythonw.exe"
if not exist "%PYW%" set "PYW="
if not defined PYW for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW (
  echo   !! Could not find pythonw.exe - skipping the logon task.
  echo      The agent will still run if you start it manually.
  goto :done_task
)
schtasks /Create /F /TN "PulseAgentSupervisor" /SC ONLOGON /TR "\"%PYW%\" \"%~dp0supervise_agent.py\"" >nul 2>&1
if errorlevel 1 (
  echo   !! Task registration failed - the agent will NOT auto-start at logon.
) else (
  echo   OK: task "PulseAgentSupervisor" will start the agent at every logon.
)
:done_task

rem If the agent is not running right now, start the supervisor immediately
rem (it also stands by safely if something is already serving port 8770).
curl -s -m 2 -o nul http://127.0.0.1:8770/health >nul 2>&1
if errorlevel 1 (
  if defined PYW (
    echo.
    echo The agent is not running - starting the supervisor now...
    start "" "%PYW%" "%~dp0supervise_agent.py"
  )
)

echo.
echo Done! Devices on your LAN can now reach:
echo   http://YOUR-PC-IP:8770/health
echo (find YOUR-PC-IP with ipconfig: the IPv4 Address line)
echo.
pause