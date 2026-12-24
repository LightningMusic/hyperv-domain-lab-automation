# Create one Generation 2 lab VM, tagged as ours.  The disk, the network and the boot media vary (install from an ISO, or boot a golden image), so those parts are inserted.
# Runs on: the Hyper-V host
# Placeholders: NAME, VM_PATH, VHD_PATH, DISK, RAM, SWITCH_ARG, NOTES, CPU, UPLINK_NIC, TPM, MEDIA

$vmName  = "__NAME__"
$vmPath  = "__VM_PATH__"
$vhdPath = "__VHD_PATH__"

__DISK__
New-VM -Name $vmName -MemoryStartupBytes __RAM__ -Generation 2 `
    -VHDPath $vhdPath -Path $vmPath __SWITCH_ARG__ | Out-Null
Set-VM -Name $vmName -Notes "__NOTES__" -AutomaticCheckpointsEnabled $false
# Dynamic Memory with a CAP: New-VM leaves the maximum at 1 TB, so one runaway guest could take the whole host's RAM.
Set-VMMemory -VMName $vmName -DynamicMemoryEnabled $true -MinimumBytes 512MB -StartupBytes __RAM__ -MaximumBytes __RAM__
Set-VMProcessor -VMName $vmName -Count __CPU__
Rename-VMNetworkAdapter -VMName $vmName -Name "Network Adapter" -NewName "Lab"
Set-VMNetworkAdapter -VMName $vmName -Name "Lab" -DeviceNaming On
Enable-VMIntegrationService -VMName $vmName -Name "Guest Service Interface"
__UPLINK_NIC__
__TPM__
__MEDIA__
Write-Output "VM created: $vmName"
