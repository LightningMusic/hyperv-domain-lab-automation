# Take a checkpoint of one lab VM: a Production checkpoint (guest-consistent), falling back to Standard if the guest cannot do one.
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, SNAPSHOT_NAME

Set-VM -Name __VM_NAME__ -CheckpointType Production
Checkpoint-VM -Name __VM_NAME__ -SnapshotName __SNAPSHOT_NAME__
