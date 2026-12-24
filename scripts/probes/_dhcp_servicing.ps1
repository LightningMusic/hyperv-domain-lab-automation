# Fragment: is the DHCP server actually SERVING?  Each time it checks Active Directory it logs "55 Authorized(servicing)" or "56 Authorization failure, stopped servicing"; the last of the two decides. (A service that started before AD DS was up shows "Running" yet answers nobody.)
# Runs on: guest domain controller (read-only; included by other probes)

$dhcpLog = Get-ChildItem 'C:\Windows\System32\dhcp\DhcpSrvLog-*.log' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$dhcpAuth = $null
if ($dhcpLog) { $dhcpAuth = Get-Content -LiteralPath $dhcpLog.FullName -ErrorAction SilentlyContinue | Where-Object { $_ -match '^(55|56),' } | Select-Object -Last 1 }
"dhcp_servicing=" + [bool](-not $dhcpAuth -or $dhcpAuth -match '^55,')
