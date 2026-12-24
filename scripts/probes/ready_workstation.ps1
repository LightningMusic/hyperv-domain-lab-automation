# `start` readiness: the workstation is ready when its lab adapter holds a real address, not the 169.254.x.x one Windows invents when no DHCP server answered. Prints ready=True|False and detail=...
# Runs on: guest workstation (read-only)

$ip = @(Get-NetIPAddress -InterfaceAlias Lab -AddressFamily IPv4 -ErrorAction SilentlyContinue | ForEach-Object { $_.IPAddress })
$real = @($ip | Where-Object { $_ -notlike '169.254*' })
"ready=" + [bool]($real.Count -gt 0)
"detail=" + $(if ($real.Count) { 'address ' + ($real -join ',') } else { 'no DHCP lease yet (address ' + ($ip -join ',') + ')' })
