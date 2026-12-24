# Create (or reuse) one security-baseline GPO, link it, and set its registry-backed policy values. Prints one line per value (ok|key|name or failed|key|name|reason) and never stops at a bad value, so the caller can report them all.
# Runs on: guest AcmePDC01
# Placeholders: GPO, COMMENT, TARGET, ROWS

Import-Module GroupPolicy
$name   = __GPO__
$target = __TARGET__
if (-not (Get-GPO -Name $name -ErrorAction SilentlyContinue)) { New-GPO -Name $name -Comment __COMMENT__ | Out-Null }
$linked = (Get-GPInheritance -Target $target).GpoLinks | Where-Object { $_.DisplayName -eq $name }
if (-not $linked) { New-GPLink -Name $name -Target $target -LinkEnabled Yes -Enforced No | Out-Null }
foreach ($row in __ROWS__) {
    $key, $valueName, $type, $data = $row -split '\|', 4
    try {
        $value = if ($type -eq 'DWord') { [uint32]$data } else { [string]$data }
        Set-GPRegistryValue -Name $name -Key $key -ValueName $valueName -Type $type -Value $value -ErrorAction Stop | Out-Null
        "ok|$key|$valueName"
    } catch {
        "failed|$key|$valueName|" + (($_.Exception.Message -split "\r?\n")[0])
    }
}
