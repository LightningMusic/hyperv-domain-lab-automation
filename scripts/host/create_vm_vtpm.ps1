# Windows 11 requires a TPM 2.0: give the VM a local key protector and enable its virtual TPM.
# Runs on: the Hyper-V host (inserted into create_vm for Windows 11)

Set-VMKeyProtector -VMName $vmName -NewLocalKeyProtector
Enable-VMTPM -VMName $vmName
