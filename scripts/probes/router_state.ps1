# Print the router's NIC/NAT/uplink state and fail if NAT or the uplink is not working (used right after the router is built).
# Runs on: guest AcmeRtr01 (read-only)

$o = [ordered]@{}
$o.Computer   = $env:COMPUTERNAME
$o.Edition    = (Get-ComputerInfo -Property WindowsProductName).WindowsProductName
$o.LabIP      = (Get-NetIPAddress -InterfaceAlias 'Lab' -AddressFamily IPv4 -ErrorAction SilentlyContinue).IPAddress -join ','
$o.UplinkIP   = (Get-NetIPAddress -InterfaceAlias 'Uplink' -AddressFamily IPv4 -ErrorAction SilentlyContinue).IPAddress -join ','
$o.Forwarding = (Get-NetIPInterface -InterfaceAlias 'Lab','Uplink' -AddressFamily IPv4 | ForEach-Object { "$($_.InterfaceAlias)=$($_.Forwarding)" }) -join ','
$o.RemoteAccess = "$((Get-Service RemoteAccess).Status)/$((Get-Service RemoteAccess).StartType)"
$o.NatInterfaces = ((netsh routing ip nat show interface 2>&1 | Out-String) -split "`r?`n" | Where-Object { $_ -match 'Lab|Uplink' }) -join ' | '
$o.PingInternet = [bool](Test-Connection 1.1.1.1 -Count 2 -Quiet -ErrorAction SilentlyContinue)
$o.ResolveName  = [bool](Resolve-DnsName microsoft.com -Type A -ErrorAction SilentlyContinue)
$o.GetEnumerator() | ForEach-Object { "{0,-14}: {1}" -f $_.Key, $_.Value }
if (-not ($o.PingInternet -and $o.NatInterfaces -match 'Uplink' -and $o.RemoteAccess -like 'Running*')) { throw "Router verification failed" }
