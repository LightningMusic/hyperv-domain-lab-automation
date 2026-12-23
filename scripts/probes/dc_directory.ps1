# verify: OUs, configured users (state and OU) and the workstation's computer account. Prints ou|, user| and computer| rows.
# Runs on: guest AcmePDC01 (read-only)
# Placeholders: USERS, COMPUTERS

Get-ADOrganizationalUnit -Filter * | ForEach-Object { "ou|" + $_.DistinguishedName }
foreach ($n in __USERS__) {
    $u = Get-ADUser -Filter "SamAccountName -eq '$n'" -ErrorAction SilentlyContinue
    if ($u) { "user|$n|$($u.Enabled)|$($u.DistinguishedName)" } else { "user|$n|MISSING|" }
}
foreach ($n in __COMPUTERS__) {
    $c = Get-ADComputer -Filter "Name -eq '$n'" -ErrorAction SilentlyContinue
    if ($c) { "computer|$n|$($c.DistinguishedName)" } else { "computer|$n|MISSING" }
}
