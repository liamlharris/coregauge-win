# Removes the PulseSensorSidecar scheduled task (self-elevates).
# Leaves the AMD driver service installed -- it is idle without the sidecar
# and removing it is not necessary. Re-install: tools\install-sidecar-task.ps1
#
# NOTE: keep this file pure ASCII with CRLF line endings (see install script).

$ErrorActionPreference = 'Stop'

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($id)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host 'Not elevated -- relaunching (accept the UAC prompt)...'
    $argLine = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
    Start-Process powershell -Verb RunAs -ArgumentList $argLine
    exit
}

$task = Get-ScheduledTask -TaskName 'PulseSensorSidecar' -ErrorAction SilentlyContinue
if ($task) {
    Stop-ScheduledTask -TaskName 'PulseSensorSidecar' -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName 'PulseSensorSidecar' -Confirm:$false
    Write-Host 'removed scheduled task PulseSensorSidecar'
} else {
    Write-Host 'task PulseSensorSidecar not registered -- nothing to do'
}
Write-Host 'done.'