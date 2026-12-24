<#
.SYNOPSIS
  Turn CPU temperature on and off with the real PawnIO driver. Needs an
  administrator and a throwaway machine. A virtual machine has no sensor, so
  this checks everything up to the reading itself.
#>
param([Parameter(Mandatory)][string]$Exe)
$ErrorActionPreference = 'Stop'
$failed = 0
function Check($name, $ok) {
    if ($ok) { Write-Host "PASS  $name" } else { Write-Host "FAIL  $name"; $script:failed++ }
}
function Wait-For($seconds, [scriptblock]$test) {
    $end = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $end) {
        try { if (& $test) { return $true } } catch { }
        Start-Sleep -Milliseconds 500
    }
    $false
}
function Sensors { Invoke-RestMethod http://127.0.0.1:8771/sensors -TimeoutSec 3 }
function Run($flag) { (Start-Process $Exe $flag -Wait -PassThru).ExitCode }
$task = 'CoreGauge CPU temperature'
$dir = Join-Path $env:ProgramFiles 'CoreGauge CPU temperature'

Write-Host "CPU: $((Get-CimInstance Win32_Processor).Name | Select-Object -First 1)"
# This machine's CPU only tries one of the two modules, so look into both files.
$modules = Join-Path (Split-Path $Exe) 'pawnio'
foreach ($m in @(@('AMDFamily17.bin', 'ioctl_read_smn'), @('IntelMSR.bin', 'ioctl_read_msr'))) {
    $text = [Text.Encoding]::Latin1.GetString([IO.File]::ReadAllBytes((Join-Path $modules $m[0])))
    Write-Host "      $($m[0]): $([regex]::Matches($text, 'ioctl_\w+').Value -join ', ')"
    Check "$($m[0]) has the function the app calls" ($text.Contains($m[1] + "`0"))
}

Check 'turning it on succeeds' ((Run '--install-cpu-temp') -eq 0)
Check 'the helper answers' (Wait-For 20 { (Sensors).ok })
$before = Sensors
Write-Host "      without PawnIO: $($before | ConvertTo-Json -Compress)"
Check 'without PawnIO there is no reading, and it says why' ($null -eq $before.cpuTempC -and $before.detail -like "PawnIO isn't running*")
Check 'the helper runs as the system account' ((Get-ScheduledTask $task).Principal.UserId -in 'SYSTEM', 'S-1-5-18')
$acl = (Get-Acl (Join-Path $dir 'CoreGaugeSensor.exe')).Access | Where-Object {
    $_.IdentityReference -match 'Users|Everyone|Authenticated' -and $_.FileSystemRights -match 'Write|Modify|FullControl' }
Check 'only administrators can replace the helper' (-not $acl)

# The very link the app opens.
$url = [regex]::Match((Get-Content (Join-Path $PSScriptRoot '..\..\src\cputemp.rs') -Raw), 'https://github\.com/namazso/PawnIO\.Setup/[^"]+').Value
$setup = Join-Path $env:TEMP 'PawnIO_setup.exe'
Invoke-WebRequest $url -OutFile $setup
$signature = Get-AuthenticodeSignature $setup
Write-Host "      PawnIO_setup.exe $((Get-Item $setup).VersionInfo.ProductVersion), $($signature.SignerCertificate.Subject)"
Check "PawnIO's download link works and the file is signed" ($signature.Status -eq 'Valid')
$p = Start-Process $setup '-install', '-silent' -PassThru
if (-not $p.WaitForExit(120000)) { $p.Kill() }
Check 'PawnIO installs' (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO')
$after = Sensors
Write-Host "      with PawnIO: $($after | ConvertTo-Json -Compress)"
Check 'the helper finds PawnIO without a restart' ($after.detail -notlike "PawnIO isn't running*")
Check 'PawnIO accepts the sensor module' ($after.detail -notlike '*refused the sensor module*')

Check 'turning it on again works' ((Run '--install-cpu-temp') -eq 0 -and (Wait-For 20 { (Sensors).ok }))
Check 'turning it off succeeds' ((Run '--remove-cpu-temp') -eq 0)
Check 'nothing is left behind' (-not (Test-Path $dir) -and -not (Get-ScheduledTask $task -ErrorAction Ignore) -and
    -not (Get-NetTCPConnection -LocalPort 8771 -State Listen -ErrorAction Ignore))
Check 'turning it off twice is fine' ((Run '--remove-cpu-temp') -eq 0)
if ($failed) { throw "$failed check(s) failed" }
