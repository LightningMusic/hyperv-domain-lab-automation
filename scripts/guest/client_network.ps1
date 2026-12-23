# Workstation: take its address, gateway and DNS from DHCP.
# Runs on: guest workstation (PowerShell Direct)

#include guest/_rename_nics

Set-NetIPInterface -InterfaceAlias 'Lab' -Dhcp Enabled
Set-DnsClientServerAddress -InterfaceAlias 'Lab' -ResetServerAddresses
Write-Output "DHCP client OK"
