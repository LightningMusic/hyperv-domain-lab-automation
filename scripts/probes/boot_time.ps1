# Print the guest's last boot time (ISO 8601); reboot_vm() waits for it to change to know the guest really restarted.
# Runs on: guest (read-only)

(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('o')
