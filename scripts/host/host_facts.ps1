# One query for everything preflight/teardown need: VMs, registered VM records, switches (with an Owned yes/no computed here), host IPs, NATs, free RAM.
# Runs on: the Hyper-V host (read-only)
# Placeholders: OWNED, SWITCH_OWNED

$vms = @(Get-VM -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ Name = $_.Name; State = "$($_.State)"; Owned = __OWNED__ } })
$registered = @(Get-CimInstance -Namespace root\virtualization\v2 -ClassName Msvm_ComputerSystem `
    -Filter "Caption='Virtual Machine'" -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ Name = $_.ElementName; Health = [int]$_.HealthState } })
$switches = @(Get-VMSwitch -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ Name = $_.Name; Id = "$($_.Id)"; Type = "$($_.SwitchType)"; Owned = __SWITCH_OWNED__ } })
$ips  = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
$nats = @(Get-NetNat -ErrorAction SilentlyContinue | ForEach-Object { $_.InternalIPInterfaceAddressPrefix })
$os   = Get-CimInstance Win32_OperatingSystem
[pscustomobject]@{
    vmms       = "$((Get-Service vmms -ErrorAction SilentlyContinue).Status)"
    freeMemGB  = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
    vms        = $vms
    registered = $registered
    switches   = $switches
    ips        = $ips
    nats       = $nats
}
