<#
.SYNOPSIS
  Build CoreGauge (release) and stage the unified 2-in-1 Windows Host+Client
  package (CoreGauge.exe + pulse-agent/ runtime + optional CoreGaugeAgent.exe +
  client README + example override config), zipped for distribution.
  Pass -ClientOnly to omit the local host runtime for remote-only PCs.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1 -SkipBuild -Smoke
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\package-client.ps1 -ClientOnly
#>
param(
    [string]$OutDir = "",          # default: <repo>\dist
    [switch]$SkipBuild,            # reuse the existing target\release exe
    [switch]$Smoke,                # run --smoke against the local agent before packing
    [switch]$ClientOnly            # omit pulse-agent host runtime (remote client only)
)
$ErrorActionPreference = 'Stop'
$root  = Split-Path $PSScriptRoot -Parent
$dist  = if ($OutDir) { $OutDir } else { Join-Path $root 'dist' }
$stage = Join-Path $dist 'CoreGauge-client'
$zip   = Join-Path $dist 'CoreGauge-client.zip'
$exe   = Join-Path $root 'target\release\CoreGauge.exe'

if (-not $SkipBuild) {
    Write-Host '== cargo build --release =='
    Push-Location $root
    try { cargo build --release } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw "cargo build failed (exit $LASTEXITCODE)" }
}
if (-not (Test-Path $exe)) { throw "release exe not found: $exe (build first or drop -SkipBuild)" }

if ($Smoke) {
    Write-Host '== smoke test =='
    & $exe --smoke
    if ($LASTEXITCODE -ne 0) { throw "smoke test failed (exit $LASTEXITCODE)" }
}

Write-Host "== staging $stage =="
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Path $stage | Out-Null
Copy-Item $exe $stage
Copy-Item (Join-Path $root 'LICENSE') (Join-Path $stage 'LICENSE.txt')
Copy-Item (Join-Path $PSScriptRoot 'README-CLIENT.txt') $stage
Copy-Item (Join-Path $PSScriptRoot 'pulsewin.example.json') $stage

if (-not $ClientOnly) {
    $agentSrc = Join-Path $root 'pulse-agent'
    $agentDst = Join-Path $stage 'pulse-agent'
    if (Test-Path $agentSrc) {
        New-Item -ItemType Directory -Path $agentDst | Out-Null
        foreach ($f in @('agent.py', 'pulse_agent_main.py', 'sensor_sidecar.py', 'supervise_agent.py', 'FIX_FIREWALL.bat', 'run_agent.bat', 'PROTOCOL.md', 'README.md')) {
            $p = Join-Path $agentSrc $f
            if (Test-Path $p) { Copy-Item $p $agentDst }
        }
        $sidecarTools = Join-Path $agentSrc 'tools'
        if (Test-Path $sidecarTools) {
            Copy-Item $sidecarTools (Join-Path $agentDst 'tools') -Recurse
        }
        $agentExe = Join-Path $agentSrc 'dist\CoreGaugeAgent.exe'
        if (Test-Path $agentExe) {
            Copy-Item $agentExe $stage
        }
    }
}

if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $zip -CompressionLevel Optimal

$zipMb = [math]::Round((Get-Item $zip).Length / 1MB, 2)
$exeMb = [math]::Round((Get-Item $exe).Length / 1MB, 2)
Write-Host ('OK  exe {0} MB  ->  zip {1} MB  ({2})' -f $exeMb, $zipMb, $zip)
Write-Host ('    staged files: ' + ((Get-ChildItem $stage | ForEach-Object Name) -join ', '))
