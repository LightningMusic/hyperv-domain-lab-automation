# Router: NIC names, Lab gateway address, Uplink DHCP, forwarding, and the Routing role; prints NEEDS_REBOOT when the role needs a restart.
# Runs on: guest AcmeRtr01 (PowerShell Direct), stage 1 of 2 - before the reboot
# Placeholders: GATEWAY, PREFIX

#include guest/_rename_nics

if (-not (Get-NetAdapter -Name 'Uplink' -ErrorAction SilentlyContinue)) { throw "Guest NIC 'Uplink' not found" }

# Lab side: the lab's default gateway
if (-not (Get-NetIPAddress -InterfaceAlias 'Lab' -IPAddress '__GATEWAY__' -ErrorAction SilentlyContinue)) {
    Get-NetIPAddress -InterfaceAlias 'Lab' -AddressFamily IPv4 -ErrorAction SilentlyContinue | Remove-NetIPAddress -Confirm:$false
    New-NetIPAddress -InterfaceAlias 'Lab' -IPAddress '__GATEWAY__' -PrefixLength __PREFIX__ | Out-Null
}

# Uplink side: DHCP from Hyper-V's Default Switch (the host NATs it, we change nothing on the host)
Set-NetIPInterface -InterfaceAlias 'Uplink' -Dhcp Enabled
Set-NetIPInterface -InterfaceAlias 'Lab', 'Uplink' -Forwarding Enabled

$restart = $false
if (-not (Get-WindowsFeature Routing).Installed) {
    $r = Install-WindowsFeature Routing -IncludeManagementTools
    if (-not $r.Success) { throw "Installing the Routing role failed: $($r.ExitCode)" }
    if ("$($r.RestartNeeded)" -ne 'No') { $restart = $true }
}
if ((Get-WindowsFeature Routing, RemoteAccess).InstallState -contains 'InstallPending') { $restart = $true }
if ($restart) { Write-Output "NEEDS_REBOOT" } else { Write-Output "NO_REBOOT_NEEDED" }
