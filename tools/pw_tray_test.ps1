# PulseWin tray-icon e2e verification (headless-friendly).
# 1) launches the test instance, 2) verifies window title, 3) captures the
# window (via pw_capture.ps1) + the taskbar tray area, 4) posts WM_CLOSE and
# verifies the window HIDES while the process stays ALIVE (tray keepalive).
# Kills nothing itself — the caller terminates the spawned test instance.
$ErrorActionPreference = "Stop"
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Win32Tray {
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr PostMessage(IntPtr hwnd, uint msg, IntPtr wParam, IntPtr lParam);
}
"@
[Win32Tray]::SetProcessDPIAware() | Out-Null
Add-Type -AssemblyName System.Drawing

$root = Split-Path $PSScriptRoot -Parent
$exe = Join-Path $root 'target\release\PulseWin.exe'
$scratch = if ($env:TMPDIR) { $env:TMPDIR } else { $env:TEMP }
$proc = Start-Process -FilePath $exe -PassThru
Start-Sleep -Seconds 5
$proc.Refresh()
Write-Output ("PID=" + $proc.Id)
Write-Output ("TITLE=" + $proc.MainWindowTitle)
Write-Output ("HASWINDOW=" + ($proc.MainWindowHandle -ne 0))
$proc | Select-Object Id, @{n='WS_MB';e={[math]::Round($_.WorkingSet64/1MB,1)}}, @{n='PM_MB';e={[math]::Round($_.PrivateMemorySize64/1MB,2)}} | Format-Table -AutoSize | Out-String -Width 160

$hwnd = $proc.MainWindowHandle
$winPng = Join-Path $scratch "pw_tray_window.png"
& (Join-Path $PSScriptRoot 'pw_capture.ps1') -TargetPid $proc.Id -Out $winPng

# --- capture the taskbar tray area (bottom-right, physical px) ---
Add-Type -AssemblyName System.Windows.Forms
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$trayW = 700; $trayH = 64
$trayBmp = New-Object System.Drawing.Bitmap $trayW, $trayH
$g2 = [System.Drawing.Graphics]::FromImage($trayBmp)
$g2.CopyFromScreen($b.Right - $trayW, $b.Bottom - $trayH, 0, 0, (New-Object System.Drawing.Size($trayW, $trayH)))
$g2.Dispose()
$trayPng = Join-Path $scratch "pw_tray_taskbar.png"
$trayBmp.Save($trayPng, [System.Drawing.Imaging.ImageFormat]::Png)
$trayBmp.Dispose()
Write-Output ("TRAYCAP -> " + $trayPng + " (screen $($b.Width)x$($b.Height))")

# --- WM_CLOSE: window must HIDE, process must STAY ALIVE ---
Start-Sleep -Seconds 1
$visBefore = [Win32Tray]::IsWindowVisible($hwnd)
[Win32Tray]::PostMessage($hwnd, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero) | Out-Null  # WM_CLOSE
Start-Sleep -Seconds 3
$proc.Refresh()
$alive = -not $proc.HasExited
$visAfter = [Win32Tray]::IsWindowVisible($hwnd)
Write-Output ("VIS_BEFORE=" + $visBefore)
Write-Output ("VIS_AFTER_WM_CLOSE=" + $visAfter + " (expect False)")
Write-Output ("PROC_ALIVE=" + $alive + " (expect True)")
if (-not $visAfter -and $alive) { Write-Output "TRAY-CLOSE-TEST PASS" } else { Write-Output "TRAY-CLOSE-TEST FAIL" }