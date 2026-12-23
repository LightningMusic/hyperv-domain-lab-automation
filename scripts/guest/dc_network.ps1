# Domain controller: static address, default gateway and itself as DNS.
# Runs on: guest AcmePDC01 (PowerShell Direct)
# Placeholders: IP, GATEWAY, PREFIX

#include guest/_rename_nics

if (-not (Get-NetIPAddress -InterfaceAlias 'Lab' -IPAddress '__IP__' -ErrorAction SilentlyContinue)) {
    Get-NetIPAddress -InterfaceAlias 'Lab' -AddressFamily IPv4 -ErrorAction SilentlyContinue | Remove-NetIPAddress -Confirm:$false
    Remove-NetRoute -InterfaceAlias 'Lab' -DestinationPrefix '0.0.0.0/0' -Confirm:$false -ErrorAction SilentlyContinue
    New-NetIPAddress -InterfaceAlias 'Lab' -IPAddress '__IP__' -PrefixLength __PREFIX__ -DefaultGateway '__GATEWAY__' | Out-Null
}
Set-DnsClientServerAddress -InterfaceAlias 'Lab' -ServerAddresses '__IP__'
Write-Output "DC network OK: __IP__"
