# Router: configure RRAS routing + NAT (Uplink public, Lab private), wait for an uplink lease, prove the router reaches the internet.
# Runs on: guest AcmeRtr01 (PowerShell Direct), stage 2 of 2 - after the reboot

if (-not (Get-Command Install-RemoteAccess -ErrorAction SilentlyContinue)) { throw "Routing role is not active (reboot did not complete it)" }
try { Install-RemoteAccess -VpnType RoutingOnly -ErrorAction Stop | Out-Null } catch { Write-Output "RemoteAccess: $($_.Exception.Message)" }
Set-Service RemoteAccess -StartupType Automatic
if ((Get-Service RemoteAccess).Status -ne 'Running') { Start-Service RemoteAccess }

# Uplink must hold a real lease (not 169.254.x) before NAT is meaningful
$lease = $false
for ($i = 0; $i -lt 18 -and -not $lease; $i++) {
    $lease = [bool](Get-NetIPAddress -InterfaceAlias 'Uplink' -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '169.254*' })
    if (-not $lease) { ipconfig /renew Uplink | Out-Null; Start-Sleep -Seconds 5 }
}
if (-not $lease) { throw "Uplink got no DHCP lease from the Default Switch" }

$nat = (netsh routing ip nat show interface 2>&1 | Out-String)
if ($nat -notmatch 'Uplink') {
    netsh routing ip nat install | Out-Null
    netsh routing ip nat add interface "Uplink" | Out-Null
    netsh routing ip nat set interface "Uplink" mode=full | Out-Null
    netsh routing ip nat add interface "Lab" mode=private | Out-Null
}
$nat = (netsh routing ip nat show interface 2>&1 | Out-String)
if ($nat -notmatch 'Uplink') { throw "RRAS NAT was not configured: $nat" }

# The router itself must reach the internet through the uplink
$ok = $false
for ($i = 0; $i -lt 12 -and -not $ok; $i++) {
    $ok = [bool](Test-Connection 1.1.1.1 -Count 1 -Quiet -ErrorAction SilentlyContinue)
    if (-not $ok) { Start-Sleep -Seconds 5 }
}
if (-not $ok) { throw "Router uplink has no internet (Default Switch NAT unreachable)" }
Write-Output "Router OK: NAT configured, uplink online"
