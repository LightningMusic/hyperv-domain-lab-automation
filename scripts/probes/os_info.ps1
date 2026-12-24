# Print "Caption|Version" of the guest's Windows (e.g. "Microsoft Windows 11 Enterprise Evaluation|10.0.26300").
# Runs on: guest (read-only)

$o = Get-CimInstance Win32_OperatingSystem; '{0}|{1}' -f $o.Caption, $o.Version
