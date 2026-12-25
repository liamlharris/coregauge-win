
"===== firewall rule ====="
New-NetFirewallRule -DisplayName "Libre Hardware Monitor" -Direction Inbound -Protocol TCP -LocalPort 8085 -Profile Private -Action Allow | Select-Object DisplayName, Enabled, Profile, Direction, Action | Out-String
"===== address ====="
Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred | Where-Object PrefixOrigin -eq Dhcp | Select-Object InterfaceAlias, IPAddress | Out-String
"===== winget install PawnIO ====="
winget install --id namazso.PawnIO --exact --accept-source-agreements --accept-package-agreements --disable-interactivity | Where-Object { $_ -match '[a-z]{4}' }
"exit $LASTEXITCODE"
winget list --id namazso.PawnIO --exact | Where-Object { $_ -match '[a-zA-Z]{4}' }
"===== Windows PowerShell 5.1 ====="
powershell -NoProfile -Command "Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature; Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO' | Select-Object DisplayName, DisplayVersion" 2>&1 | Out-String
exit 0
