# Press Enter through the Hyper-V keyboard for a few seconds: it answers 'Press any key to boot from CD or DVD' AND selects 'Windows Setup' in the Windows Boot Manager menu that follows on some media (Space would cancel that menu's auto-select timer and leave it waiting for Enter).
# Runs on: the Hyper-V host
# Placeholders: VM_NAME, SECONDS

$vm = Get-CimInstance -Namespace root\virtualization\v2 -ClassName Msvm_ComputerSystem -Filter "ElementName='__VM_NAME__'"
$kb = Get-CimAssociatedInstance -InputObject $vm -ResultClassName Msvm_Keyboard
$end = (Get-Date).AddSeconds(__SECONDS__)
while ((Get-Date) -lt $end) {
    Invoke-CimMethod -InputObject $kb -MethodName TypeKey -Arguments @{ keyCode = [uint32]13 } | Out-Null
    Start-Sleep -Milliseconds 500
}
