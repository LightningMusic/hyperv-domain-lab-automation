# Give a lab VM a new memory size: Dynamic Memory capped at that size, the same shape create_vm gives it. The VM must be Off (Hyper-V refuses to change startup memory otherwise).
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, RAM

$vm = Get-VM -Name __VM_NAME__ -ErrorAction Stop
if ($vm.State -ne 'Off') { throw "$($vm.Name) is $($vm.State); its memory can only be changed while it is Off" }
Set-VMMemory -VMName $vm.Name -DynamicMemoryEnabled $true -MinimumBytes 512MB -StartupBytes __RAM__ -MaximumBytes __RAM__
Write-Output "$($vm.Name): memory is now __RAM__"
