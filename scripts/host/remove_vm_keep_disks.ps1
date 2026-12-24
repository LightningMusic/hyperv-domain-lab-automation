# Unregister one of our VMs and leave its disk files where they are (the golden image's disk is kept; the VM around it is not needed).
# Runs on: the Hyper-V host
# Placeholders: NAME, OWNED

$vm = Get-VM -Name "__NAME__" -ErrorAction Stop
if (-not (__OWNED__)) { throw "VM '__NAME__' is not owned by this lab; refusing to remove it." }
if ($vm.State -ne 'Off') { throw "VM '__NAME__' is $($vm.State), not Off; refusing to remove it." }
Remove-VM -Name "__NAME__" -Force
Write-Output "VM removed (disks kept): __NAME__"
