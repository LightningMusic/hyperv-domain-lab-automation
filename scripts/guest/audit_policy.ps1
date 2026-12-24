# Set advanced audit policy on this computer, one subcategory per row, by GUID (so a localized Windows works too). Prints ok|guid or failed|guid|reason for each.
# Runs on: a domain-joined lab VM
# Placeholders: ROWS

foreach ($row in __ROWS__) {
    $guid, $success, $failure = $row -split '\|', 3
    $s = if ($success -eq 'true') { 'enable' } else { 'disable' }
    $f = if ($failure -eq 'true') { 'enable' } else { 'disable' }
    $out = & auditpol.exe /set /subcategory:$guid /success:$s /failure:$f 2>&1
    if ($LASTEXITCODE -eq 0) { "ok|$guid" } else { "failed|$guid|" + (($out | Out-String).Trim() -split "\r?\n")[0] }
}
