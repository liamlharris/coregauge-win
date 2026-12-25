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

Section 'integrity: a normal program against one with higher rights'
Copy-Item "$env:WINDIR\System32\taskkill.exe" .\tk-medium.exe
New-Item -ItemType Directory en-US -Force | Out-Null; Copy-Item "$env:WINDIR\System32\en-US\taskkill.exe.mui" en-US\tk-medium.exe.mui
icacls .\tk-medium.exe /setintegritylevel medium
Start-Hung
cmd /c '.\tk-medium.exe /F /IM HungGame.exe 2>&1'; Start-Sleep 1; "alive: $(Alive)"
Section 'Alt+F4'
Press @(0x12,0x73); Start-Sleep 6; "alive after Alt+F4: $(Alive)"; Jpg 'a-altf4'
Press @(0x1B); Get-Process HungGame -ErrorAction Ignore | Stop-Process -Force; Start-Sleep 1; Start-Hung
Section 'Task Manager behind the game'
Press @(0x11,0x10,0x1B); Start-Sleep 5; "taskmgr running: $([bool](Get-Process Taskmgr -ErrorAction Ignore)), game alive: $(Alive)"; Jpg 'b-ctrl-shift-esc'
Get-Process Taskmgr -ErrorAction Ignore | Stop-Process -Force
Section 'new desktop'
Press @(0x5B,0x11,0x44); Start-Sleep 4; Jpg 'c-new-desktop'
Press @(0x11,0x10,0x1B); Start-Sleep 5; Jpg 'd-new-desktop-taskmgr'
Get-Process Taskmgr -ErrorAction Ignore | Stop-Process -Force
Press @(0x5B,0x11,0x73); Start-Sleep 3
Section 'typing blind into Win+R'
"alive before: $(Alive)"
Press @(0x5B,0x52); Start-Sleep 3; Type-Text 'taskkill /f /im hunggame.exe'; Start-Sleep 1; Jpg 'e-blind-run'
Press @(0x0D); Start-Sleep 4; "alive after: $(Alive)"
exit 0
