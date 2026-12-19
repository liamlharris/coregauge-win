# Pulse sensor sidecar installer -- self-elevates (accept the UAC prompt once).
#
# Does two things, both idempotent (safe to re-run after edits):
#   1. Installs the AMD Ryzen Master driver service if missing -- pnputil on
#      the SDK's signed .inf (the SDK is already on disk; nothing downloaded).
#   2. Registers + starts scheduled task "PulseSensorSidecar":
#      pythonw sensor_sidecar.py, RunLevel Highest, at logon, unlimited
#      runtime, auto-restart (1 min x 999) if it ever dies.
#
# Uninstall: tools\uninstall-sidecar-task.ps1 (removes the task, leaves the
# AMD driver installed -- harmless without it).
#
# NOTE: keep this file pure ASCII with CRLF line endings -- Windows PowerShell
# 5.1 misreads BOM-less UTF-8 non-ASCII bytes and corrupts string parsing.

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $here
$script = Join-Path $root 'sensor_sidecar.py'
$sdkBin = 'C:\Program Files\AMD\RyzenMasterSDK\bin'
$inf = Join-Path $sdkBin 'AMDRyzenMasterDriver.inf'
$svcPattern = 'AMDRyzenMasterDriver*'  # service name varies by SDK version (V16/V29/...)

# --- self-elevate ---
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host 'Not elevated -- relaunching (accept the UAC prompt)...'
    $argLine = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
    Start-Process powershell -Verb RunAs -ArgumentList $argLine
    exit
}

# --- locate pythonw ---
$pythonw = $null
$py314 = $env:LOCALAPPDATA + '\Programs\Python\Python314\pythonw.exe'
$py313 = $env:LOCALAPPDATA + '\Programs\Python\Python313\pythonw.exe'
$py312 = $env:LOCALAPPDATA + '\Programs\Python\Python312\pythonw.exe'
foreach ($cand in @($py314, $py313, $py312)) {
    if (Test-Path $cand) { $pythonw = $cand; break }
}
if (-not $pythonw) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $pythonw = $cmd.Source }
}
if (-not $pythonw) {
    Write-Error 'pythonw.exe not found -- install Python 3 first'
    exit 1
}
if (-not (Test-Path $script)) {
    Write-Error ('missing ' + $script)
    exit 1
}
Write-Host ('pythonw: ' + $pythonw)

# --- 1. driver service ---
$svc = Get-Service -Name $svcPattern -ErrorAction SilentlyContinue | Select-Object -First 1
if ($svc) {
    Write-Host ('driver service ' + $svc.Name + ' already installed (status: ' + $svc.Status + ')')
} elseif (Test-Path $inf) {
    Write-Host 'installing AMD Ryzen Master driver service (pnputil)...'
    $out = & pnputil.exe /add-driver "$inf" /install 2>&1
    $out | ForEach-Object { Write-Host $_ }
    Start-Sleep -Seconds 2
    $svc = Get-Service -Name $svcPattern -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($svc) {
        Write-Host ('installed (status: ' + $svc.Status + ')')
    } else {
        Write-Warning 'pnputil finished but the service is not visible yet -- a reboot may complete it'
    }
} else {
    Write-Warning ('driver inf not found at ' + $inf + ' -- install the AMD Ryzen Master SDK first; the sidecar will serve null temps until then')
}

# --- 2. scheduled task (stop a running instance first: re-runs restart it) ---
$existing = Get-ScheduledTask -TaskName 'PulseSensorSidecar' -ErrorAction SilentlyContinue
if ($existing -and $existing.State -ne 'Ready') {
    Stop-ScheduledTask -TaskName 'PulseSensorSidecar' -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}
$argScript = '"' + $script + '"'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $argScript -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartInterval (New-TimeSpan -Minutes 1) -RestartCount 999 -StartWhenAvailable
Register-ScheduledTask -TaskName 'PulseSensorSidecar' -Action $action -Trigger $trigger -Settings $settings -RunLevel Highest -Force | Out-Null
Write-Host 'registered scheduled task PulseSensorSidecar (elevated, at logon)'

Start-ScheduledTask -TaskName 'PulseSensorSidecar'
Start-Sleep -Seconds 3
$state = (Get-ScheduledTask -TaskName 'PulseSensorSidecar').State
$info = Get-ScheduledTaskInfo -TaskName 'PulseSensorSidecar'
Write-Host ('task state: ' + $state + ' (last run: ' + $info.LastRunTime + ')')
Write-Host ('sidecar log: ' + (Join-Path $root 'sensor_sidecar.log'))
Write-Host 'done.'