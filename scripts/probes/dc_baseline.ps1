# verify: the security-baseline GPOs exist, are linked and enabled, and hold the values the tool sets.
# Runs on: guest AcmePDC01 (read-only)
# Placeholders: GPOS, ROWS

Import-Module GroupPolicy
foreach ($spec in __GPOS__) {
    $name, $target = $spec -split '\|', 2
    $exists = [bool](Get-GPO -Name $name -ErrorAction SilentlyContinue)
    $linked = [bool]((Get-GPInheritance -Target $target -ErrorAction SilentlyContinue).GpoLinks | Where-Object { $_.DisplayName -eq $name -and $_.Enabled })
    "bgpo|$name|$exists|$linked"
}
# A registry string comes back with its terminating NUL attached (char 0); numbers do not.
foreach ($row in __ROWS__) {
    $name, $key, $valueName = $row -split '\|', 3
    $v = Get-GPRegistryValue -Name $name -Key $key -ValueName $valueName -ErrorAction SilentlyContinue
    "bval|$name|$key|$valueName|" + $(if ($v) { ([string]$v.Value).TrimEnd([char]0) } else { 'MISSING' })
}
