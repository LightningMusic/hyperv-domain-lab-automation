# Give each guest NIC the name Hyper-V gave it (Lab / Uplink) using consistent device naming; fails if 'Lab' is missing.
# Runs on: guest (fragment)

Get-NetAdapterAdvancedProperty -RegistryKeyword HyperVNetworkAdapterName -ErrorAction SilentlyContinue |
    ForEach-Object { if ($_.Name -ne $_.DisplayValue) { Rename-NetAdapter -Name $_.Name -NewName $_.DisplayValue } }
if (-not (Get-NetAdapter -Name 'Lab' -ErrorAction SilentlyContinue)) { throw "Guest NIC 'Lab' not found" }
