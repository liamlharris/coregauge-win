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
Add-Type @"
using System; using System.Runtime.InteropServices;
public class M { [DllImport("user32.dll")] public static extern bool SetCursorPos(int x,int y); [DllImport("user32.dll")] public static extern void mouse_event(uint f,uint x,uint y,uint d,UIntPtr e);
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
 public static string Front(){ var s=new System.Text.StringBuilder(200); GetWindowText(GetForegroundWindow(),s,200); return s.ToString(); } }
"@
function Start-Hung { Start-Process $game; Start-Sleep 2; [M]::SetCursorPos(500,400) | Out-Null; [M]::mouse_event(2,0,0,0,[UIntPtr]::Zero); [M]::mouse_event(4,0,0,0,[UIntPtr]::Zero); Start-Sleep 9; "front window: $([M]::Front())" }
function Alive { [bool](Get-Process HungGame -ErrorAction Ignore) }


function Emit($file) { $b=[Convert]::ToBase64String([IO.File]::ReadAllBytes($file)); Write-Host "IMGSTART $(Split-Path $file -Leaf)"; for ($i=0; $i -lt $b.Length; $i+=4000) { Write-Host ("IMG " + $b.Substring($i, [Math]::Min(4000, $b.Length-$i))) }; Write-Host 'IMGEND' }
function Jpg($name) { Shot $name; $i=[Drawing.Image]::FromFile("$PWD\shots\$name.png"); $i.Save("$PWD\shots\$name.jpg",[Drawing.Imaging.ImageFormat]::Jpeg); $i.Dispose(); Emit "$PWD\shots\$name.jpg" }
$game = "$PWD\HungGame.exe"
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /out:$game guide-test\HungGame.cs


Section 'shortcut with a key combination'
$l = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Desktop'))\\End frozen apps.lnk")
$l.TargetPath = 'taskkill.exe'; $l.Arguments = '/F /FI "STATUS eq NOT RESPONDING"'; $l.Hotkey = 'CTRL+ALT+K'; $l.Save()
"target: $($l.TargetPath) $($l.Arguments) $($l.Hotkey)"; Start-Sleep 4
Start-Hung; "alive before: $(Alive)"
Press @(0x11,0x12,0x4B); Start-Sleep 5; "alive after: $(Alive)"
Section 'Alt+F4'
if (-not (Alive)) { Start-Hung }
if ([M]::Front() -like 'Hung game*') { Press @(0x12,0x73); Start-Sleep 7; "alive after Alt+F4: $(Alive), front: $([M]::Front())"; Jpg 'a-altf4' }
exit 0
