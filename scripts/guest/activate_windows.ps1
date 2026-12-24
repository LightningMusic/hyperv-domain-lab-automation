# Ask Windows to activate online now, then print the license state. An evaluation Windows does this by itself eventually; a fresh Windows 11 evaluation reads as "expired" (status 5, no end date) until it has, so the lab does it at once. It never changes a key or re-arms the evaluation.
# Runs on: a lab VM that can reach the internet through the router

$out = (& cscript.exe //nologo "$env:SystemRoot\System32\slmgr.vbs" /ato 2>&1 | Out-String).Trim()
Start-Sleep -Seconds 8
$p = Get-CimInstance SoftwareLicensingProduct -Filter "PartialProductKey IS NOT NULL AND Name LIKE 'Windows%'" | Select-Object -First 1
"license_status=$($p.LicenseStatus)"
"grace_minutes=$($p.GracePeriodRemaining)"
"slmgr=" + (($out -split "\r?\n" | Where-Object { $_.Trim() } | Select-Object -Last 1))
