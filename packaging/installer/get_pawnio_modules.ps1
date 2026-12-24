<#
.SYNOPSIS
  Download the two signed PawnIO modules the installer ships (see src/cputemp.rs).
  The version is pinned here and named in pawnio/NOTICE.txt: change all three together.
#>
param([Parameter(Mandatory)][string]$OutDir)
$ErrorActionPreference = 'Stop'
$version = '0.2.12'
$sha256 = '09698897ce19b92f1043a2e322cfcf0b1fe823e0b576971b178a65244fb0af9d'

$work = Join-Path ([IO.Path]::GetTempPath()) 'pawnio-modules'
Remove-Item $work -Recurse -Force -ErrorAction Ignore
New-Item -ItemType Directory $work, $OutDir -Force | Out-Null
$zip = Join-Path $work 'modules.zip'
$name = "release_$($version -replace '\.', '_').zip"
Invoke-WebRequest "https://github.com/namazso/PawnIO.Modules/releases/download/$version/$name" -OutFile $zip
$got = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
if ($got -ne $sha256) { throw "PawnIO modules ${version}: expected $sha256, got $got" }
Expand-Archive $zip $work
foreach ($file in 'AMDFamily17.bin', 'IntelMSR.bin') {
    Copy-Item (Get-ChildItem $work -Recurse -Filter $file | Select-Object -First 1).FullName $OutDir
}
Copy-Item (Join-Path $PSScriptRoot 'pawnio\*') $OutDir
Get-ChildItem $OutDir | Format-Table Name, Length
