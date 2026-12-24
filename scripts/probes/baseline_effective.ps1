# verify: the registry values the security baseline delivers are really in effect on this computer, and its audit policy is set.
# Runs on: a domain-joined lab VM (read-only)
# Placeholders: ROWS, AUDIT

foreach ($row in __ROWS__) {
    $key, $valueName = $row -split '\|', 2
    $p = Get-ItemProperty -Path ($key -replace '^HKLM\\', 'HKLM:\') -Name $valueName -ErrorAction SilentlyContinue
    "beff|$key|$valueName|" + $(if ($p) { [string]$p.$valueName } else { 'MISSING' })
}
# auditpol prints CSV with /r; the Inclusion Setting column reads "Success", "Failure", "Success and Failure" or "No Auditing".
foreach ($guid in __AUDIT__) {
    $line = (& auditpol.exe /get /subcategory:$guid /r 2>$null | ConvertFrom-Csv)
    "baudit|$guid|" + $(if ($line) { [string]$line.'Inclusion Setting' } else { 'MISSING' })
}
