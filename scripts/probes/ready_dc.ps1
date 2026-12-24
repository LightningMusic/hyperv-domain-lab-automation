# `start` readiness: the domain controller is ready when AD DS, DNS, DHCP, ADWS, Netlogon and Kerberos are running, the directory actually ANSWERS (ADWS reports Running a while before it listens), and the DHCP server is serving (a workstation that boots before it answers comes up with no address). Prints ready=True|False and detail=...
# Runs on: guest domain controller (read-only)

$down = @('NTDS', 'DNS', 'DHCPServer', 'ADWS', 'Netlogon', 'KDC' | Where-Object { (Get-Service $_ -ErrorAction SilentlyContinue).Status -ne 'Running' })
$adAnswers = $false
if ($down.Count -eq 0) { try { $null = Get-ADDomain -ErrorAction Stop; $adAnswers = $true } catch { } }
#include probes/_dhcp_servicing
$serving = (-not $dhcpAuth) -or ($dhcpAuth -match '^55,')
"ready=" + [bool](($down.Count -eq 0) -and $adAnswers -and $serving)
"detail=" + $(if ($down.Count) { 'not running yet: ' + ($down -join ', ') }
              elseif (-not $adAnswers) { 'services are running but Active Directory is not answering queries yet' }
              elseif (-not $serving) { 'DHCP server is running but stopped servicing (it started before Active Directory was up)' }
              else { 'all services running, directory answering, DHCP serving' })
