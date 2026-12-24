# verify: DNS zones/records/forwarders, DHCP scope/options/authorization/reservations, shares, data volume and the baseline GPO.
# Runs on: guest AcmePDC01 (read-only)
# Placeholders: ZONES, RECORD_HOSTS, DOMAIN, SCOPE_NAME, DC_IP, SHARES, HOMES, GPO, DOMAIN_DN

Import-Module DnsServer
foreach ($z in __ZONES__) { "zone|$z|" + [bool](Get-DnsServerZone -Name $z -ErrorAction SilentlyContinue) }
foreach ($h in __RECORD_HOSTS__) {
    $rec = Get-DnsServerResourceRecord -ZoneName __DOMAIN__ -Name $h -RRType A -ErrorAction SilentlyContinue
    "rec|$h|" + (($rec.RecordData.IPv4Address | ForEach-Object { $_.IPAddressToString }) -join ',')
}
"forwarders=" + (((Get-DnsServerForwarder).IPAddress | ForEach-Object { $_.IPAddressToString }) -join ',')

$s = Get-DhcpServerv4Scope -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq __SCOPE_NAME__ }
if ($s) {
    "scope|$($s.Name)|$($s.StartRange)|$($s.EndRange)|$($s.State)"
    $id = $s.ScopeId
    "opt3=" + ((Get-DhcpServerv4OptionValue -ScopeId $id -OptionId 3 -ErrorAction SilentlyContinue).Value -join ',')
    "opt6=" + ((Get-DhcpServerv4OptionValue -ScopeId $id -OptionId 6 -ErrorAction SilentlyContinue).Value -join ',')
    "opt15=" + ((Get-DhcpServerv4OptionValue -ScopeId $id -OptionId 15 -ErrorAction SilentlyContinue).Value -join ',')
    foreach ($r in Get-DhcpServerv4Reservation -ScopeId $id -ErrorAction SilentlyContinue) { "reservation|$($r.IPAddress)|$($r.ClientId)|$($r.Name)" }
} else { "scope|MISSING" }
"dhcp_authorized=" + [bool](Get-DhcpServerInDC -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress.IPAddressToString -eq __DC_IP__ })
#include probes/_dhcp_servicing

foreach ($n in __SHARES__) {
    $x = Get-SmbShare -Name $n -ErrorAction SilentlyContinue
    "share|$n|" + $x.Path + "|" + [bool]($x -and (Test-Path -LiteralPath $x.Path))
}
foreach ($p in __HOMES__) { "home|$p|" + [bool](Test-Path -LiteralPath $p) }
$v = Get-Volume -DriveLetter E -ErrorAction SilentlyContinue
"data_volume=" + $v.DriveType + "/" + $v.FileSystem

Import-Module GroupPolicy
$g = Get-GPO -Name __GPO__ -ErrorAction SilentlyContinue
"gpo_exists=" + [bool]$g
"gpo_linked=" + [bool]((Get-GPInheritance -Target __DOMAIN_DN__).GpoLinks | Where-Object { $_.DisplayName -eq __GPO__ -and $_.Enabled })
# Get-GPRegistryValue hands back a registry string with its terminating NUL (char 0) attached; the policy itself is exact.
foreach ($v in Get-GPRegistryValue -Name __GPO__ -Key 'HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -ErrorAction SilentlyContinue) { "gpoval|$($v.ValueName)|$(([string]$v.Value).TrimEnd([char]0))" }
