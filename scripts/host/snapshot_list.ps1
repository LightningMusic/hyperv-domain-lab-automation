# List the checkpoints of the given lab VMs as `snap|vm|name|created` rows.
# Runs on: the Hyper-V host (read-only)
# Placeholders: VM_NAMES

foreach ($n in __VM_NAMES__) {
    foreach ($s in Get-VMSnapshot -VMName $n -ErrorAction SilentlyContinue) {
        "snap|$n|$($s.Name)|$($s.CreationTime.ToString('o'))"
    }
}
