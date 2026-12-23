# verify: RRAS state, NAT interfaces, Lab/Uplink addresses, internet reachability. Prints key=value lines.
# Runs on: guest AcmeRtr01 (read-only)

$nat = (netsh routing ip nat show interface 2>&1 | Out-String)
"remoteaccess=" + (Get-Service RemoteAccess -ErrorAction SilentlyContinue).Status
"nat_uplink=" + [bool]($nat -match 'Uplink')
"nat_lab=" + [bool]($nat -match 'Lab')
"lab_ip=" + ((Get-NetIPAddress -InterfaceAlias Lab -AddressFamily IPv4 -ErrorAction SilentlyContinue).IPAddress -join ',')
"uplink_ip=" + ((Get-NetIPAddress -InterfaceAlias Uplink -AddressFamily IPv4 -ErrorAction SilentlyContinue).IPAddress -join ',')
"internet=" + [bool](Test-Connection 1.1.1.1 -Count 2 -Quiet -ErrorAction SilentlyContinue)
