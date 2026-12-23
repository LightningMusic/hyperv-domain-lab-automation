# Describe the lab's switch and which VMs are attached (each with an Owned yes/no computed here) so `doctor` can decide whether it is provably ours.
# Runs on: the Hyper-V host (read-only)
# Placeholders: SWITCH_NAME, VM_OWNED, SWITCH_OWNED

$sw = Get-VMSwitch -Name "__SWITCH_NAME__" -ErrorAction SilentlyContinue
if ($sw) {
    $names = @(Get-VMNetworkAdapter -All -ErrorAction SilentlyContinue |
        Where-Object { -not $_.IsManagementOs -and $_.SwitchName -eq "__SWITCH_NAME__" -and $_.VMName } |
        ForEach-Object { $_.VMName } | Sort-Object -Unique)
    $rows = @(foreach ($n in $names) { $v = Get-VM -Name $n -ErrorAction SilentlyContinue
        [pscustomobject]@{ Name = $n; Owned = [bool]($v -and __VM_OWNED__) } })
    [pscustomobject]@{ Id = "$($sw.Id)"; Type = "$($sw.SwitchType)"; Owned = __SWITCH_OWNED__; Vms = $rows }
}
