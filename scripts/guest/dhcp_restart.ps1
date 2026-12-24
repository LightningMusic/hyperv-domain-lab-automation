# Domain controller: restart the DHCP server so it re-checks its authorization now that Active Directory is up (it gave up when it started before AD DS did), then confirm it is serving.
# Runs on: guest domain controller (PowerShell Direct)

Restart-Service -Name DHCPServer -Force
$deadline = (Get-Date).AddSeconds(60)
do {
    Start-Sleep -Seconds 3
    $f = Get-ChildItem 'C:\Windows\System32\dhcp\DhcpSrvLog-*.log' | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    $last = Get-Content -LiteralPath $f.FullName | Where-Object { $_ -match '^(55|56),' } | Select-Object -Last 1
} while ((Get-Date) -lt $deadline -and $last -notmatch '^55,')
if ($last -notmatch '^55,') { throw "DHCP server restarted but is not servicing: $last" }
Write-Output "DHCP server is servicing"
