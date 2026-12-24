# Boot media for a fresh install: the Windows ISO first (boot device), the answer-file ISO second.
# Runs on: the Hyper-V host (inserted into create_vm)
# Placeholders: INSTALL_ISO, UNATTEND_ISO

# Install media first (boot device), answer-file ISO second
Add-VMDvdDrive -VMName $vmName -Path "__INSTALL_ISO__"
$boot = Get-VMDvdDrive -VMName $vmName | Where-Object { $_.Path -ieq "__INSTALL_ISO__" } | Select-Object -First 1
Set-VMFirmware -VMName $vmName -FirstBootDevice $boot
Add-VMDvdDrive -VMName $vmName -Path "__UNATTEND_ISO__"
