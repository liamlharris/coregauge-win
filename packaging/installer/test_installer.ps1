<#
.SYNOPSIS
  Install CoreGauge-Setup.exe on this (throwaway) machine, let it update itself
  to a newer build served from localhost, then uninstall it.
#>
param([Parameter(Mandatory)][string]$Setup, [Parameter(Mandatory)][string]$NewerSetup,
      [Parameter(Mandatory)][string]$NewerVersion, [string]$Shot = "")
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
function Health { (Invoke-RestMethod http://127.0.0.1:8770/health -TimeoutSec 2).ok }
function Setup-Version { (Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8B5E9E0B-5D0C-4C55-9C7E-0F0B8B6C7A41}_is1' -ErrorAction Ignore).DisplayVersion }
function Run-Value { (Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run').CoreGauge }
function Install($exe) { (Start-Process $exe '/VERYSILENT', '/SUPPRESSMSGBOXES', "/LOG=$work\setup.log" -Wait -PassThru).ExitCode }
function Sha($file) { (Get-FileHash $file -Algorithm SHA256).Hash.ToLower() }

$env:PULSE_NO_ELEVATE = '1'   # nobody is here to answer a UAC prompt
$app = Join-Path $env:LOCALAPPDATA 'Programs\CoreGauge'
$exe = Join-Path $app 'CoreGauge.exe'
$work = Join-Path $env:TEMP 'cg-installer-test'
$feed = Join-Path $work 'feed'
Remove-Item $work -Recurse -Force -ErrorAction Ignore
New-Item -ItemType Directory $feed | Out-Null
$oldVersion = (Get-Item $Setup).VersionInfo.ProductVersion.Trim()

# The update feed: what GitHub's releases/latest answers, on localhost.
$base = 'http://127.0.0.1:8099'
Copy-Item $NewerSetup (Join-Path $feed 'CoreGauge-Setup.exe')
@{ tag_name = "v$NewerVersion"; assets = @('CoreGauge-Setup.exe', 'SHA256SUMS' | ForEach-Object {
    @{ name = $_; browser_download_url = "$base/$_" } }) } | ConvertTo-Json -Depth 4 |
    Set-Content (Join-Path $feed 'latest.json') -Encoding ascii
$sums = Join-Path $feed 'SHA256SUMS'
"$('0' * 64)  CoreGauge-Setup.exe" | Set-Content $sums -Encoding ascii
$server = Start-Process python '-m', 'http.server', '8099', '--bind', '127.0.0.1', '--directory', $feed -PassThru -WindowStyle Hidden -RedirectStandardError (Join-Path $work 'feed.log')

try {
    # An older portable copy is running and paired.
    $portable = Join-Path $work 'portable'
    Copy-Item (Join-Path $PSScriptRoot '..\..\pulse-agent\dist\PulseAgent') $portable -Recurse
    '{"token":"portable-token","relayEnabled":false}' | Set-Content (Join-Path $portable 'config.json') -Encoding ascii
    Start-Process (Join-Path $portable 'PulseAgent.exe') -WindowStyle Hidden
    Check 'portable agent runs first' (Wait-For 40 { Health })

    Check 'installer succeeds' ((Install $Setup) -eq 0)
    Check 'installed version is registered' ((Setup-Version) -eq $oldVersion)
    Check 'portable agent was stopped' (-not (Get-Process PulseAgent -ErrorAction Ignore))
    Check 'Start menu shortcut' (Test-Path "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\CoreGauge.lnk")
    Check 'starts at sign-in, in the tray' ((Run-Value) -eq "`"$exe`" --minimized")

    # First run against a feed whose checksum is wrong: nothing may be installed.
    $env:PULSE_UPDATE_URL = "$base/latest.json"
    $before = Sha $exe
    Start-Process $exe
    Check 'the app starts the installed agent' (Wait-For 40 { Health })
    $config = Join-Path $app 'pulse-agent\config.json'
    $token = (Get-Content $config -Raw | ConvertFrom-Json).token
    Check 'pairing token carried over from the portable copy' ($token -eq 'portable-token')
    Check 'the app downloads the update by itself' (Wait-For 40 { (Get-Content (Join-Path $work 'feed.log') -Raw) -match 'GET /CoreGauge-Setup.exe' })
    Start-Sleep 5
    Check 'an update with a bad checksum is refused' ((Sha $exe) -eq $before -and (Setup-Version) -eq $oldVersion)
    if ($Shot) {
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        $b = [Windows.Forms.SystemInformation]::VirtualScreen
        $bmp = [Drawing.Bitmap]::new($b.Width, $b.Height)
        [Drawing.Graphics]::FromImage($bmp).CopyFromScreen($b.Location, [Drawing.Point]::Empty, $b.Size)
        $bmp.Save($Shot)
    }
    Start-Process $exe
    Start-Sleep 3
    Check 'a second launch reuses the running app' (@(Get-Process CoreGauge).Count -eq 1)

    # The user turns off sign-in start; then the good update arrives in the tray.
    Get-Process CoreGauge | Stop-Process -Force
    Remove-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' CoreGauge
    "$(Sha $NewerSetup)  CoreGauge-Setup.exe" | Set-Content $sums -Encoding ascii
    $settings = Join-Path $app 'coregauge.json'
    $json = Get-Content $settings -Raw | ConvertFrom-Json
    Check 'the check time was saved' ($json.last_update_check -gt 0)
    $json.last_update_check = 0
    $json | ConvertTo-Json | Set-Content $settings -Encoding ascii
    $oldPid = (Start-Process $exe '--minimized' -PassThru).Id
    Check 'the app updates itself' (Wait-For 90 { (Setup-Version) -eq $NewerVersion })
    Check 'the app restarts in the tray' (Wait-For 40 {
        $p = Get-CimInstance Win32_Process -Filter "Name='CoreGauge.exe'"
        $p -and $p.ProcessId -ne $oldPid -and $p.CommandLine -like '*--minimized*' })
    Check 'the new program file is in place' ((Sha $exe) -ne $before)
    Check 'the agent is back' (Wait-For 40 { Health })
    Check 'the pairing token survived' ((Get-Content $config -Raw | ConvertFrom-Json).token -eq $token)
    Check 'the sign-in choice survived' (-not (Run-Value))
    Check 'the download was cleaned up' (Wait-For 15 { -not (Test-Path "$env:TEMP\CoreGauge-update") })

    $un = Start-Process (Join-Path $app 'unins000.exe') '/VERYSILENT', '/SUPPRESSMSGBOXES' -Wait -PassThru
    Check 'uninstall succeeds' ($un.ExitCode -eq 0)
    Check 'uninstall stops everything' (-not (Get-Process CoreGauge, PulseAgent -ErrorAction Ignore))
    Check 'uninstall leaves nothing behind' (Wait-For 15 { -not (Test-Path $app) })
}
finally {
    Get-Process CoreGauge, PulseAgent -ErrorAction Ignore | Stop-Process -Force
    Stop-Process $server -ErrorAction Ignore
    if ($failed) {
        Get-Content "$work\feed.log", "$work\setup.log" -ErrorAction Ignore
        Get-ChildItem $app -ErrorAction Ignore
    }
}
if ($failed) { throw "$failed check(s) failed" }
