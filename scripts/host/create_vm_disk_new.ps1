# A new, empty, dynamically expanding system disk (the OS is installed from an ISO).
# Runs on: the Hyper-V host (inserted into create_vm)
# Placeholders: DISK_SIZE

New-VHD -Path $vhdPath -SizeBytes __DISK_SIZE__ -Dynamic | Out-Null
