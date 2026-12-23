# Delete one named checkpoint of one lab VM (Hyper-V merges its changes into the parent disk).
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, SNAPSHOT_NAME

Get-VMSnapshot -VMName __VM_NAME__ -Name __SNAPSHOT_NAME__ | Remove-VMSnapshot -Confirm:$false
