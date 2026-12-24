# Domain controller: make the DHCP server wait for Active Directory at boot. Without this it can start first, fail its authorization check ("Unreachable domain"), and stop serving until restarted, so a restarted lab hands out no addresses.
# Runs on: guest domain controller (PowerShell Direct)

$deps = @((Get-Service -Name DHCPServer).ServicesDependedOn | ForEach-Object { $_.Name })
if ($deps -notcontains 'NTDS') {
    $all = @($deps + 'NTDS') | Select-Object -Unique
    sc.exe config DHCPServer depend= ($all -join '/') | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "could not change the DHCP service dependencies (sc.exe exit code $LASTEXITCODE)" }
}
Write-Output ("DHCPServer depends on: " + (@((Get-Service -Name DHCPServer).ServicesDependedOn | ForEach-Object { $_.Name }) -join ', '))
