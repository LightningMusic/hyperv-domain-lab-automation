# verify: domain join, secure channel, DHCP lease, internet reachable through the router, GPO applied.
# Runs on: guest workstation (read-only)
# Placeholders: GPO_RE

$c = Get-CimInstance Win32_ComputerSystem
"domain=" + $c.Domain
"joined=" + $c.PartOfDomain
"secure_channel=" + (Test-ComputerSecureChannel -ErrorAction SilentlyContinue)
$i = Get-NetIPConfiguration -InterfaceAlias Lab -ErrorAction SilentlyContinue
"ip=" + $i.IPv4Address.IPAddress
"gateway=" + $i.IPv4DefaultGateway.NextHop
"dns=" + ($i.DNSServer.ServerAddresses -join ',')
"dhcp=" + (Get-NetIPInterface -InterfaceAlias Lab -AddressFamily IPv4 -ErrorAction SilentlyContinue).Dhcp
# -Port and -TraceRoute are different parameter sets of Test-NetConnection, so they are two calls.
$t = Test-NetConnection 1.1.1.1 -Port 443 -WarningAction SilentlyContinue
"tcp443=" + $t.TcpTestSucceeded
$r = Test-NetConnection 1.1.1.1 -TraceRoute -Hops 3 -WarningAction SilentlyContinue
"first_hop=" + ($r.TraceRoute | Select-Object -First 1)
"resolves=" + [bool](Resolve-DnsName microsoft.com -Type A -ErrorAction SilentlyContinue)
"gpo_applied=" + [bool]((gpresult /r /scope computer | Out-String) -match __GPO_RE__)
