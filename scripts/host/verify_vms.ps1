# Report the hardware, network attachment and mounted media of the named lab VMs as rows (missing|vm, vm|..., nic|..., dvd|...) for `verify`. Only the named VMs are read, and never their Notes.
# Runs on: the Hyper-V host (read-only)
# Placeholders: VM_NAMES

foreach ($n in __VM_NAMES__) {
    $vm = Get-VM -Name $n -ErrorAction SilentlyContinue
    if (-not $vm) { "missing|$n"; continue }
    $mem = Get-VMMemory -VMName $n
    'vm|{0}|{1}|{2}|{3}|{4}|{5}|{6}' -f $n, $vm.State, $vm.Generation, $vm.ProcessorCount, $mem.DynamicMemoryEnabled, [int]($mem.Startup / 1MB), [int]($mem.Maximum / 1MB)
    foreach ($nic in @(Get-VMNetworkAdapter -VMName $n)) {
        $sw = $null
        if ($nic.SwitchName) { $sw = Get-VMSwitch -Name $nic.SwitchName -ErrorAction SilentlyContinue | Select-Object -First 1 }
        if ($sw) { 'nic|{0}|{1}|{2}|{3}|{4}|{5}' -f $n, $nic.Name, $sw.Name, "$($sw.Id)".ToLower(), $sw.SwitchType, $nic.Connected }
        else     { 'nic|{0}|{1}|none|none|none|False' -f $n, $nic.Name }
    }
    foreach ($d in @(Get-VMDvdDrive -VMName $n)) { if ($d.Path) { 'dvd|{0}|{1}' -f $n, (Split-Path -Leaf $d.Path) } }
}
