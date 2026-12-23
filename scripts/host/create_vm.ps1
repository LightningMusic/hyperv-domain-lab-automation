# Create one Generation 2 lab VM on the private lab switch, tagged as ours, with the install ISO as first boot device and the answer-file ISO second.
# Runs on: the Hyper-V host
# Placeholders: NAME, VM_PATH, VHD_PATH, DISK_SIZE, RAM, SWITCH, NOTES, CPU, UPLINK_NIC, TPM, INSTALL_ISO, UNATTEND_ISO

$vmName  = "__NAME__"
$vmPath  = "__VM_PATH__"
$vhdPath = "__VHD_PATH__"

New-VHD -Path $vhdPath -SizeBytes __DISK_SIZE__ -Dynamic | Out-Null
New-VM -Name $vmName -MemoryStartupBytes __RAM__ -Generation 2 `
    -VHDPath $vhdPath -Path $vmPath -SwitchName "__SWITCH__" | Out-Null
Set-VM -Name $vmName -Notes "__NOTES__" -AutomaticCheckpointsEnabled $false
Set-VMProcessor -VMName $vmName -Count __CPU__
Rename-VMNetworkAdapter -VMName $vmName -Name "Network Adapter" -NewName "Lab"
Set-VMNetworkAdapter -VMName $vmName -Name "Lab" -DeviceNaming On
Enable-VMIntegrationService -VMName $vmName -Name "Guest Service Interface"
__UPLINK_NIC__
__TPM__
# Install media first (boot device), answer-file ISO second
Add-VMDvdDrive -VMName $vmName -Path "__INSTALL_ISO__"
$boot = Get-VMDvdDrive -VMName $vmName | Where-Object { $_.Path -ieq "__INSTALL_ISO__" } | Select-Object -First 1
Set-VMFirmware -VMName $vmName -FirstBootDevice $boot
Add-VMDvdDrive -VMName $vmName -Path "__UNATTEND_ISO__"
Write-Output "VM created: $vmName"
