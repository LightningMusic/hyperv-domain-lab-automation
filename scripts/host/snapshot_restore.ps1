# Roll one lab VM back to a named checkpoint (discards everything the VM has done since).
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, SNAPSHOT_NAME

Restore-VMSnapshot -VMName __VM_NAME__ -Name __SNAPSHOT_NAME__ -Confirm:$false
