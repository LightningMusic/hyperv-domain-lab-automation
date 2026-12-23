# Press Space through the Hyper-V keyboard for a few seconds so 'Press any key to boot from CD or DVD' lets Setup start.
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, SECONDS

$vm = Get-CimInstance -Namespace root\virtualization\v2 -ClassName Msvm_ComputerSystem -Filter "ElementName='__VM_NAME__'"
$kb = Get-CimAssociatedInstance -InputObject $vm -ResultClassName Msvm_Keyboard
$end = (Get-Date).AddSeconds(__SECONDS__)
while ((Get-Date) -lt $end) {
    Invoke-CimMethod -InputObject $kb -MethodName TypeKey -Arguments @{ keyCode = [uint32]32 } | Out-Null
    Start-Sleep -Milliseconds 500
}
