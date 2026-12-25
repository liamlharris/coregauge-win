$ErrorActionPreference = 'Continue'
New-Item -ItemType Directory shots -Force | Out-Null
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type @"
using System; using System.Runtime.InteropServices;
public class K {
  [DllImport("user32.dll")] public static extern void keybd_event(byte k, byte s, uint f, UIntPtr e);
  public static void Down(byte k){ keybd_event(k,0,0,UIntPtr.Zero); }
  public static void Up(byte k){ keybd_event(k,0,2,UIntPtr.Zero); }
}
"@
function Press([byte[]]$keys) { foreach ($k in $keys) { [K]::Down($k); Start-Sleep -Milliseconds 60 }; [array]::Reverse($keys); foreach ($k in $keys) { [K]::Up($k); Start-Sleep -Milliseconds 60 } }
function Type-Text($t) { foreach ($c in $t.ToUpper().ToCharArray()) { $s=$false; $v=[byte][char]$c
    if ($c -eq '/') { $v=0xBF } elseif ($c -eq '.') { $v=0xBE } elseif ($c -eq ' ') { $v=0x20 }
    [K]::Down($v); [K]::Up($v); Start-Sleep -Milliseconds 40 } }
function Shot($name) { try { $b=[Windows.Forms.SystemInformation]::VirtualScreen; $bmp=[Drawing.Bitmap]::new($b.Width,$b.Height)
    $g=[Drawing.Graphics]::FromImage($bmp); $g.CopyFromScreen($b.Location,[Drawing.Point]::Empty,$b.Size); $bmp.Save("$PWD\shots\$name.png"); $g.Dispose(); $bmp.Dispose() } catch { "shot $name failed: $_" } }
function Section($t) { Write-Host "`n===== $t =====" }
function Start-Hung { Start-Process $game; Start-Sleep 8 }
function Alive { [bool](Get-Process HungGame -ErrorAction Ignore) }

Section 'machine'
(Get-CimInstance Win32_OperatingSystem).Caption + ' ' + (Get-CimInstance Win32_OperatingSystem).Version
(Get-CimInstance Win32_Processor).Name
[Environment]::UserInteractive

Section 'WMI thermal zone'
try { Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop | Select-Object InstanceName, @{n='Celsius';e={$_.CurrentTemperature/10-273.15}} | Out-String } catch { "ERROR: $_" }
Section 'Win32_TemperatureProbe'
Get-CimInstance Win32_TemperatureProbe | Select-Object Name, CurrentReading | Out-String
Section 'Thermal Zone Information counter'
try { (Get-Counter '\Thermal Zone Information(*)\Temperature' -ErrorAction Stop).CounterSamples | Out-String } catch { "ERROR: $_" }

Section 'build the hung game'
$game = "$PWD\HungGame.exe"
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /out:$game guide-test\HungGame.cs
Test-Path $game

Section 'not responding filter'
Start-Hung; Shot '1-hung'
cmd /c 'tasklist /FI "STATUS eq NOT RESPONDING"'
Section 'taskkill without /F'
cmd /c 'taskkill /IM HungGame.exe'; Start-Sleep 6; "alive after 6 s: $(Alive)"
Section 'taskkill /F /IM'
cmd /c 'taskkill /F /IM HungGame.exe'; Start-Sleep 1; "alive after 1 s: $(Alive)"
Section 'taskkill /F /FI not responding'
Start-Hung
cmd /c 'taskkill /F /FI "STATUS eq NOT RESPONDING"'; Start-Sleep 1; "alive after 1 s: $(Alive)"

Section 'without admin rights'
Start-Hung
runas /trustlevel:0x20000 "cmd /c taskkill /F /IM HungGame.exe > $env:PUBLIC\basic.txt 2>&1"
Start-Sleep 5; Get-Content "$env:PUBLIC\basic.txt"; "alive: $(Alive)"

Section 'Task Manager behind the game'
Press @(0x11,0x10,0x1B); Start-Sleep 5; Shot '2-ctrl-shift-esc'
"taskmgr running: $([bool](Get-Process Taskmgr -ErrorAction Ignore))"
Get-Process Taskmgr -ErrorAction Ignore | Stop-Process -Force
Section 'new desktop, Win+Ctrl+D'
Press @(0x5B,0x11,0x44); Start-Sleep 4; Shot '3-new-desktop'
Press @(0x11,0x10,0x1B); Start-Sleep 5; Shot '4-new-desktop-taskmgr'
Get-Process Taskmgr -ErrorAction Ignore | Stop-Process -Force
Press @(0x5B,0x11,0x73); Start-Sleep 3; Shot '5-desktop-closed'
Section 'typing blind into Win+R'
"alive before: $(Alive)"
Press @(0x5B,0x52); Start-Sleep 3; Type-Text 'taskkill /f /im hunggame.exe'; Start-Sleep 1; Shot '6-blind-run'
Press @(0x0D); Start-Sleep 4; "alive after: $(Alive)"; Shot '7-after-blind-run'
Get-Process HungGame -ErrorAction Ignore | Stop-Process -Force

Section 'CoreGauge 1.2.0 from the website'
$env:PULSE_NO_ELEVATE = '1'
Invoke-WebRequest https://github.com/liamlharris/coregauge-win/releases/latest/download/CoreGauge-Setup.exe -OutFile setup.exe
"setup version $((Get-Item setup.exe).VersionInfo.ProductVersion), signature $((Get-AuthenticodeSignature setup.exe).Status)"
"exit $((Start-Process .\setup.exe '/VERYSILENT','/SUPPRESSMSGBOXES' -Wait -PassThru).ExitCode)"
$app = "$env:LOCALAPPDATA\Programs\CoreGauge"
'{"token":"guide-test","relayEnabled":false}' | Set-Content "$app\pulse-agent\config.json" -Encoding ascii
Get-Process CoreGauge*, HungGame -ErrorAction Ignore | Stop-Process -Force
Start-Process "$app\CoreGauge.exe"
$h = @{ 'X-Pulse-Token' = 'guide-test' }
for ($i=0; $i -lt 60; $i++) { try { if ((Invoke-RestMethod http://127.0.0.1:8770/health -TimeoutSec 2).ok) { break } } catch { }; Start-Sleep 1 }
Start-Sleep 5
$s = Invoke-RestMethod http://127.0.0.1:8770/snapshot -Headers $h
"cpu: $($s.cpu | ConvertTo-Json -Compress -Depth 5)"
Section 'the PawnIO pop-up'
Start-Sleep 40; Shot '8-popup'
$p = Get-Process CoreGauge | Where-Object MainWindowHandle -ne 0 | Select-Object -First 1
pwsh -NoProfile -File tools\pw_capture.ps1 -TargetPid $p.Id -Out "$PWD\shots\9-popup-window.png"
Section 'CoreGauge ends the hung game'
Start-Hung; Shot '10-hung-with-coregauge'
$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '127.*' } | Select-Object -First 1).IPAddress
$list = Invoke-RestMethod "http://${ip}:8770/processes" -Headers $h
$row = @($list.processes) | Where-Object name -eq 'HungGame.exe' | Select-Object -First 1
"row: $($row | ConvertTo-Json -Compress)"
$id = (Get-Process HungGame).Id
$t = Measure-Command { $script:r = Invoke-RestMethod "http://${ip}:8770/processes/kill" -Method Post -Headers $h -ContentType application/json -Body (@{ pid = $id } | ConvertTo-Json) }
"answer: $($r | ConvertTo-Json -Compress) in $([int]$t.TotalMilliseconds) ms"; Start-Sleep 1; "alive after 1 s: $(Alive)"
$dwm = (Get-Process dwm | Select-Object -First 1).Id
try { Invoke-RestMethod http://127.0.0.1:8770/processes/kill -Method Post -Headers $h -ContentType application/json -Body (@{ pid = $dwm } | ConvertTo-Json) } catch { "dwm: $($_.Exception.Response.StatusCode) $($_.ErrorDetails.Message)" }

Section 'PawnIO version commands'
"before: [$((Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO' -ErrorAction Ignore).DisplayVersion)]"
Invoke-WebRequest https://github.com/namazso/PawnIO.Setup/releases/latest/download/PawnIO_setup.exe -OutFile pawnio.exe
Start-Process .\pawnio.exe '-install','-silent' -Wait
"after: [$((Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO').DisplayVersion)]"
cmd /c 'sc query PawnIO'
Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO' | Select-Object DisplayName, DisplayVersion, Publisher | Out-String
Start-Sleep 6; pwsh -NoProfile -File tools\pw_capture.ps1 -TargetPid $p.Id -Out "$PWD\shots\11-turn-on-window.png"
"install helper: $((Start-Process "$app\CoreGauge.exe" '--install-cpu-temp' -Wait -PassThru).ExitCode)"
Start-Sleep 3
Invoke-RestMethod http://127.0.0.1:8771/sensors | ConvertTo-Json
(Get-CimInstance -Namespace root\Microsoft\Windows\DeviceGuard Win32_DeviceGuard | Select-Object SecurityServicesRunning | Out-String)
Section 'winget'
try { winget --version; winget show --id namazso.PawnIO --accept-source-agreements } catch { "no winget: $_" }

Section 'Libre Hardware Monitor web server'
Get-Process CoreGauge* | Stop-Process -Force
Invoke-WebRequest https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/download/v0.9.6/LibreHardwareMonitor.zip -OutFile lhm.zip
if (Test-Path lhm.zip) {
  Expand-Archive lhm.zip lhm -Force; Get-ChildItem lhm -Filter *.exe | Select-Object Name, @{n='v';e={$_.VersionInfo.ProductVersion}} | Out-String
  $x = (Get-ChildItem lhm -Recurse -Filter LibreHardwareMonitor.exe | Select-Object -First 1)
  '<?xml version="1.0" encoding="utf-8"?><configuration><appSettings><add key="runWebServerMenuItem" value="true" /></appSettings></configuration>' | Set-Content (Join-Path $x.DirectoryName 'LibreHardwareMonitor.config')
  Start-Process $x.FullName -WorkingDirectory $x.DirectoryName; Start-Sleep 20; Shot '12-lhm'
  Get-NetTCPConnection -State Listen -LocalPort 8085 -ErrorAction Ignore | Select-Object LocalAddress, LocalPort | Out-String
  try { $w = Invoke-WebRequest "http://${ip}:8085/" -TimeoutSec 8; "page: $($w.StatusCode), $($w.Content.Length) characters" } catch { "page: $_" }
  try { (Invoke-WebRequest "http://${ip}:8085/data.json" -TimeoutSec 8).Content.Substring(0, 600) } catch { "data: $_" }
}
exit 0
