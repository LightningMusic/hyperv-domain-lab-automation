# verify: Remote Desktop is allowed, requires Network Level Authentication, is open in the firewall, and is listening.
# Runs on: a domain controller or workstation lab VM (read-only)

$ts = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
"rdp_allowed=" + ((Get-ItemProperty -Path $ts -Name fDenyTSConnections -ErrorAction SilentlyContinue).fDenyTSConnections -eq 0)
"rdp_nla=" + ((Get-ItemProperty -Path "$ts\WinStations\RDP-Tcp" -Name UserAuthentication -ErrorAction SilentlyContinue).UserAuthentication -eq 1)
"rdp_firewall=" + [bool](Get-NetFirewallRule -Group '@FirewallAPI.dll,-28752' -ErrorAction SilentlyContinue | Where-Object { $_.Enabled -eq 'True' -and $_.Direction -eq 'Inbound' })
"rdp_service=" + (Get-Service -Name TermService -ErrorAction SilentlyContinue).Status
"rdp_listening=" + [bool](Get-NetTCPConnection -LocalPort 3389 -State Listen -ErrorAction SilentlyContinue)
