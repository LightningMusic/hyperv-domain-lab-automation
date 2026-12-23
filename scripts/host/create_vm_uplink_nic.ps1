# Router only: a second NIC named Uplink on the Hyper-V Default Switch, which is how the lab reaches the internet.
# Runs on: the Hyper-V host (inserted into create_vm for the router)
# Placeholders: UPLINK_ID

$uplink = Get-VMSwitch -Id "__UPLINK_ID__" -ErrorAction Stop
Add-VMNetworkAdapter -VMName $vmName -Name "Uplink" -SwitchName $uplink.Name
Set-VMNetworkAdapter -VMName $vmName -Name "Uplink" -DeviceNaming On
