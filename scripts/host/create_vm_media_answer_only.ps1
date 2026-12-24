# Boot media for a golden-image VM: only the answer-file ISO (the disk already holds Windows; the answer file names the computer and sets the password on first boot).
# Runs on: the Hyper-V host (inserted into create_vm)
# Placeholders: UNATTEND_ISO

Add-VMDvdDrive -VMName $vmName -Path "__UNATTEND_ISO__"
