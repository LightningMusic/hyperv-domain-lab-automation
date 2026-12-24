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
# "Free" RAM means AVAILABLE RAM (free + the standby cache Windows hands over the moment a VM needs it), the figure
# Task Manager shows as Available; FreePhysicalMemory alone ignores the cache and refuses labs that would fit.
$os   = Get-CimInstance Win32_OperatingSystem
$mem  = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory -ErrorAction SilentlyContinue
$availGB = if ($mem -and $mem.AvailableMBytes) { $mem.AvailableMBytes / 1024 } else { $os.FreePhysicalMemory / 1MB }
[pscustomobject]@{
    vmms       = "$((Get-Service vmms -ErrorAction SilentlyContinue).Status)"
    freeMemGB  = [math]::Round($availGB, 1)
    vms        = $vms
    registered = $registered
    switches   = $switches
    ips        = $ips
    nats       = $nats
}
