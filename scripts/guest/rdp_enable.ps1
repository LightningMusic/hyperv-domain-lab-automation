# Turn on Remote Desktop with Network Level Authentication required: allow connections, require NLA, open the built-in firewall rules, make sure the service runs, and report whether something is listening on port 3389.
# Runs on: a domain controller or workstation lab VM

$ts = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
Set-ItemProperty -Path $ts -Name fDenyTSConnections -Value 0
Set-ItemProperty -Path "$ts\WinStations\RDP-Tcp" -Name UserAuthentication -Value 1
# The "Remote Desktop" rule group is addressed by its resource id, which is the same on every Windows language.
Enable-NetFirewallRule -Group '@FirewallAPI.dll,-28752'
Set-Service -Name TermService -StartupType Automatic
if ((Get-Service -Name TermService).Status -ne 'Running') { Start-Service -Name TermService }
$listening = $false
foreach ($i in 1..30) {
    if (Get-NetTCPConnection -LocalPort 3389 -State Listen -ErrorAction SilentlyContinue) { $listening = $true; break }
    Start-Sleep -Seconds 1
}
"rdp_listening=$listening"
