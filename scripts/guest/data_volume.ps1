# Domain controller: initialize the first data disk as NTFS E: (moving empty DVD drives off E:) so the shares have somewhere to live.
# Runs on: guest AcmePDC01 (PowerShell Direct)

$ErrorActionPreference = 'Stop'
# E: must be the data volume.  The (now empty) DVD drives from the install can be holding
# letters, so move any optical drive off E: first.
Get-CimInstance Win32_Volume -Filter "DriveType = 5" | Where-Object { $_.DriveLetter -eq 'E:' } |
    ForEach-Object { Set-CimInstance -InputObject $_ -Property @{ DriveLetter = 'Z:' } }

$existing = Get-Volume -DriveLetter E -ErrorAction SilentlyContinue
if ($existing -and $existing.DriveType -eq 'Fixed' -and $existing.FileSystem -eq 'NTFS') { Write-Output "E: already ready"; return }

$d = Get-Disk | Where-Object { -not $_.IsBoot -and -not $_.IsSystem } | Sort-Object Number | Select-Object -First 1
if (-not $d) { throw "No data disk found on this server" }
if ($d.IsOffline)  { Set-Disk -Number $d.Number -IsOffline  $false }
if ($d.IsReadOnly) { Set-Disk -Number $d.Number -IsReadOnly $false }
if ($d.PartitionStyle -eq 'RAW') { Initialize-Disk -Number $d.Number -PartitionStyle GPT }
if (-not (Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | Where-Object { $_.Type -eq 'Basic' })) {
    New-Partition -DiskNumber $d.Number -UseMaximumSize -DriveLetter E | Format-Volume -FileSystem NTFS -NewFileSystemLabel Data -Confirm:$false | Out-Null
}
if (-not (Test-Path 'E:\')) { throw "Data volume E: is not available" }
Write-Output "E: ready (NTFS, Data)"
