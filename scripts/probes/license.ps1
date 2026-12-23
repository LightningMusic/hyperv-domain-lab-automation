# Print "LicenseStatus|GracePeriodMinutes|ProductName" for the guest's Windows license (1 = licensed; 5 = notification/expired).
# Runs on: guest (read-only)

$p = Get-CimInstance SoftwareLicensingProduct -Filter "PartialProductKey IS NOT NULL AND Name LIKE 'Windows%'" | Select-Object -First 1; '{0}|{1}|{2}' -f $p.LicenseStatus, $p.GracePeriodRemaining, $p.Name
