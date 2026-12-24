# Print the name of every VM of THIS TOOL (any lab) whose system disk is built on a given golden image (directly or through a chain of differencing disks).
# Runs on: the Hyper-V host (read-only; only VMs carrying a 'hvlab:' tag are looked at)
# Placeholders: PATH, OWNED

$golden = "__PATH__"
foreach ($vm in @(Get-VM -ErrorAction SilentlyContinue | Where-Object { __OWNED__ })) {
    foreach ($d in @($vm.HardDrives)) {
        $p = $d.Path
        for ($i = 0; $i -lt 16 -and $p; $i++) {
            $v = Get-VHD -Path $p -ErrorAction SilentlyContinue
            if (-not $v) { break }
            if ($v.Path -ieq $golden) { $vm.Name; break }
            $p = $v.ParentPath
        }
    }
}
