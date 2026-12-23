# verify: AD/DNS/DHCP services, domain identity and role, password and lockout policy. Prints key=value lines.
# Runs on: guest AcmePDC01 (read-only)

foreach ($n in 'NTDS','DNS','DHCPServer','ADWS','Netlogon','KDC') { "svc_$n=" + (Get-Service $n -ErrorAction SilentlyContinue).Status }
$d = Get-ADDomain
"domain=" + $d.DNSRoot
"netbios=" + $d.NetBIOSName
"role=" + (Get-CimInstance Win32_ComputerSystem).DomainRole
$p = Get-ADDefaultDomainPasswordPolicy
"minlen=" + $p.MinPasswordLength
"maxage_days=" + [int]$p.MaxPasswordAge.TotalDays
"complexity=" + $p.ComplexityEnabled
"lockout_threshold=" + $p.LockoutThreshold
"lockout_duration_min=" + [int]$p.LockoutDuration.TotalMinutes
"lockout_window_min=" + [int]$p.LockoutObservationWindow.TotalMinutes
