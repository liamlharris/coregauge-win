<#
.SYNOPSIS
  Install a freshly built (unsigned) MSIX on this machine and check that it
  behaves like a Store install. Run elevated: it trusts a throwaway
  certificate, and removes both the app and the certificate afterwards.
#>
param([Parameter(Mandatory)][string]$Msix, [Parameter(Mandatory)][string]$SdkBin, [string]$Shot = "")
$ErrorActionPreference = 'Stop'
$failed = 0
function Check($name, $ok) {
    if ($ok) { Write-Host "PASS  $name" } else { Write-Host "FAIL  $name"; $script:failed++ }
}
function Wait-For($seconds, [scriptblock]$test) {
    for ($i = 0; $i -lt $seconds; $i++) {
        try { if (& $test) { return $true } } catch { }
        Start-Sleep 1
    }
    $false
}
function Health { (Invoke-RestMethod http://127.0.0.1:8770/health -TimeoutSec 2).ok }

$work = Join-Path $env:TEMP "cg-msix-test"
Remove-Item $work -Recurse -Force -ErrorAction Ignore
New-Item -ItemType Directory $work | Out-Null
$signed = Join-Path $work 'signed.msix'
Copy-Item $Msix $signed
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::OpenRead($signed)
$reader = [IO.StreamReader]::new($zip.GetEntry('AppxManifest.xml').Open())
[xml]$manifest = $reader.ReadToEnd()
$reader.Dispose(); $zip.Dispose()
$name = $manifest.Package.Identity.Name

$cert = New-SelfSignedCertificate -Type Custom -Subject $manifest.Package.Identity.Publisher `
    -KeyUsage DigitalSignature -FriendlyName 'CoreGauge MSIX test' -CertStoreLocation Cert:\CurrentUser\My `
    -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3', '2.5.29.19={text}')
$cer = Join-Path $work 'test.cer'
Export-Certificate -Cert $cert -FilePath $cer | Out-Null
Import-Certificate -FilePath $cer -CertStoreLocation Cert:\LocalMachine\TrustedPeople | Out-Null
try {
    & (Join-Path $SdkBin 'signtool.exe') sign /fd SHA256 /sha1 $cert.Thumbprint $signed | Out-Null
    if ($LASTEXITCODE) { throw 'signtool failed' }
    Add-AppxPackage $signed
    $pkg = Get-AppxPackage $name
    Check 'package installs' ($null -ne $pkg)
    # Store rules: no driver, so none of the CPU temperature offer (packaging/README.md).
    Check 'the package has no driver modules' (-not (Get-ChildItem $pkg.InstallLocation -Recurse | Where-Object Name -match 'pawnio|AMDFamily|IntelMSR'))
    $rules = Get-NetFirewallApplicationFilter | Where-Object Program -like '*pulse-agent\CoreGaugeAgent.exe'
    Check 'manifest firewall rule registered' ($null -ne $rules)

    Start-Process "shell:AppsFolder\$($pkg.PackageFamilyName)!CoreGauge"
    Check 'first launch starts the bundled agent' (Wait-For 40 { Health })
    $data = Join-Path $env:LOCALAPPDATA "Packages\$($pkg.PackageFamilyName)\LocalCache\Local\PulseAgent"
    Check 'agent data is in the package data folder' (Test-Path (Join-Path $data 'config.json'))
    $agent = Get-Process CoreGaugeAgent
    Check 'agent runs from the package' ($agent.Path -like "$($pkg.InstallLocation)*")
    $token = (Get-Content (Join-Path $data 'config.json') -Raw | ConvertFrom-Json).token
    # The agent answers 503 until its first reading is in.
    $null = Wait-For 20 { $script:snap = Invoke-RestMethod http://127.0.0.1:8770/snapshot -Headers @{ 'X-Pulse-Token' = $token }; $true }
    Check 'snapshot has live CPU, memory and processes' (
        $null -ne $snap.cpu.usage -and $snap.memory.totalGB -gt 0 -and $snap.processes.Count -gt 5)

    $udp = Get-NetFirewallApplicationFilter | Where-Object Program -like '*pulse-agent\CoreGaugeAgent.exe' |
        Get-NetFirewallRule | Get-NetFirewallPortFilter | Where-Object { $_.Protocol -eq 'UDP' -and $_.LocalPort -eq '5353' }
    Check 'manifest discovery firewall rule registered' ($null -ne $udp)
    python -m pip install --quiet psutil
    python (Join-Path $PSScriptRoot '..\..\pulse-agent\test_discovery.py') --probe 8770 | Out-Host
    Check 'installed agent is announced on the network' ($LASTEXITCODE -eq 0)

    if ($Shot) {
        Start-Sleep 6
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        $b = [Windows.Forms.SystemInformation]::VirtualScreen
        $bmp = [Drawing.Bitmap]::new($b.Width, $b.Height)
        [Drawing.Graphics]::FromImage($bmp).CopyFromScreen($b.Location, [Drawing.Point]::Empty, $b.Size)
        $bmp.Save($Shot)
    }
    Start-Process "shell:AppsFolder\$($pkg.PackageFamilyName)!CoreGauge"
    Start-Sleep 5
    Check 'a second launch reuses the running app' (@(Get-Process CoreGauge).Count -eq 1)
    # The Store updates this copy. The app's own updater saves the time of each check.
    $settings = Join-Path $data 'coregauge.json'
    $checked = (Test-Path $settings) -and (Get-Content $settings -Raw | ConvertFrom-Json).last_update_check
    Check 'the self-updater stays off' (-not $checked -and -not (Test-Path (Join-Path $pkg.InstallLocation 'unins000.exe')))
}
finally {
    Get-Process CoreGauge, CoreGaugeAgent, PulseAgent -ErrorAction Ignore | Stop-Process -Force
    Get-AppxPackage $name | Remove-AppxPackage
    Check 'uninstall removes the data folder' (-not ($data -and (Test-Path $data)))
    Remove-Item "Cert:\LocalMachine\TrustedPeople\$($cert.Thumbprint)", "Cert:\CurrentUser\My\$($cert.Thumbprint)"
}
if ($failed) { throw "$failed check(s) failed" }
