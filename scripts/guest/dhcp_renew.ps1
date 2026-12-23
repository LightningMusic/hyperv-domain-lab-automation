# Workstation: ask for a DHCP lease now and fail if only a 169.254 address results.
# Runs on: guest workstation (PowerShell Direct)

ipconfig /renew | Out-Null
$a = Get-NetIPAddress -InterfaceAlias 'Lab' -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '169.254*' }
if (-not $a) { throw "No DHCP lease yet on 'Lab'" }
Write-Output "Lease: $($a.IPAddress)"
