# Remove a broken VM REGISTRATION (health state 25, invisible to Get-VM) through the management service. Deletes no files.
# Runs on: the Hyper-V host
# Placeholders: VM_NAME

$ns  = 'root\virtualization\v2'
$svc = Get-CimInstance -Namespace $ns -ClassName Msvm_VirtualSystemManagementService
$vm  = Get-CimInstance -Namespace $ns -ClassName Msvm_ComputerSystem -Filter "ElementName='__VM_NAME__' AND Caption='Virtual Machine' AND HealthState=25"
if (-not $vm) { Write-Output "not a ghost: __VM_NAME__"; exit }
$r = Invoke-CimMethod -InputObject $svc -MethodName DestroySystem -Arguments @{ AffectedSystem = $vm }
if ($r.ReturnValue -eq 4096) {
    do { Start-Sleep -Milliseconds 500; $job = Get-CimInstance -InputObject $r.Job } while ($job.JobState -in 2,3,4)
    if ($job.JobState -ne 7) { throw "DestroySystem failed: $($job.ErrorDescription)" }
}
Write-Output "cleared: __VM_NAME__"
