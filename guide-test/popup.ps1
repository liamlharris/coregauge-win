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


function Emit($file) { $b=[Convert]::ToBase64String([IO.File]::ReadAllBytes($file)); Write-Host "IMGSTART $(Split-Path $file -Leaf)"; for ($i=0; $i -lt $b.Length; $i+=4000) { Write-Host ("IMG " + $b.Substring($i, [Math]::Min(4000, $b.Length-$i))) }; Write-Host 'IMGEND' }
function Jpg($name) { Shot $name; $i=[Drawing.Image]::FromFile("$PWD\shots\$name.png"); $i.Save("$PWD\shots\$name.jpg",[Drawing.Imaging.ImageFormat]::Jpeg); $i.Dispose(); Emit "$PWD\shots\$name.jpg" }
$game = "$PWD\HungGame.exe"
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /out:$game guide-test\HungGame.cs
Section 'CoreGauge 1.2.0 from the website'
$env:PULSE_NO_ELEVATE = '1'
Invoke-WebRequest https://github.com/liamlharris/coregauge-win/releases/latest/download/CoreGauge-Setup.exe -OutFile setup.exe
"setup version $((Get-Item setup.exe).VersionInfo.ProductVersion), signature $((Get-AuthenticodeSignature setup.exe).Status)"
"exit $((Start-Process .\setup.exe '/VERYSILENT','/SUPPRESSMSGBOXES' -Wait -PassThru).ExitCode)"
$app = "$env:LOCALAPPDATA\Programs\CoreGauge"
'{"token":"guide-test","relayEnabled":false}' | Set-Content "$app\pulse-agent\config.json" -Encoding ascii
Get-Process CoreGauge*, HungGame -ErrorAction Ignore | Stop-Process -Force
Get-Command Set-DisplayResolution -ErrorAction Ignore | Out-String
try { Set-DisplayResolution -Width 1920 -Height 1200 -Force } catch { "res: $_" }
"screen $([Windows.Forms.Screen]::PrimaryScreen.Bounds)"
Add-Type @"
using System; using System.Runtime.InteropServices;
public class W { [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr h,int x,int y,int w,int t,bool r); [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h); }
"@
$env:SLINT_SCALE_FACTOR = "2"
Start-Process "$app\CoreGauge.exe"
$h = @{ 'X-Pulse-Token' = 'guide-test' }
for ($i=0; $i -lt 60; $i++) { try { if ((Invoke-RestMethod http://127.0.0.1:8770/health -TimeoutSec 2).ok) { break } } catch { }; Start-Sleep 1 }
Start-Sleep 5
$s = Invoke-RestMethod http://127.0.0.1:8770/snapshot -Headers $h
"cpu: $($s.cpu | ConvertTo-Json -Compress -Depth 5)"
Section "the PawnIO pop-up"
Start-Sleep 38
$p = Get-Process CoreGauge | Where-Object MainWindowHandle -ne 0 | Select-Object -First 1
[W]::MoveWindow($p.MainWindowHandle, 0, -320, 1000, 1140, $true); [W]::SetForegroundWindow($p.MainWindowHandle); Start-Sleep 4; Jpg 'screen'
pwsh -NoProfile -File tools\pw_capture.ps1 -TargetPid $p.Id -Out "$PWD\shots\9-popup-window.png"

Emit "$PWD\shots\9-popup-window.png"
Invoke-WebRequest https://github.com/namazso/PawnIO.Setup/releases/latest/download/PawnIO_setup.exe -OutFile pawnio.exe
Start-Process .\pawnio.exe '-install','-silent' -Wait
Start-Sleep 6; pwsh -NoProfile -File tools\pw_capture.ps1 -TargetPid $p.Id -Out "$PWD\shots\11-turn-on-window.png"
Emit "$PWD\shots\11-turn-on-window.png"
exit 0
