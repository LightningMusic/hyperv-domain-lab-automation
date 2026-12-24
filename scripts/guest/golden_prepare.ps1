# Capture a freshly installed image: remove every cached answer file (one left behind would win over the answer file a new VM is given), then run Sysprep, which generalizes Windows and powers the VM off.
# Runs on: guest (changes it; the VM is a golden-image build VM that is about to be captured)

$ErrorActionPreference = 'Stop'

# Setup caches the answer file it used; a copy under Panther is read BEFORE removable media on the next boot.
foreach ($f in 'C:\Windows\Panther\unattend.xml', 'C:\Windows\Panther\Unattend\Unattend.xml', 'C:\Windows\Panther\Unattend\Autounattend.xml',
               'C:\Windows\System32\Sysprep\unattend.xml', 'C:\Unattend.xml', 'C:\Autounattend.xml') {
    Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
}
# Old Sysprep logs would make a failure look like it came from this run.
Remove-Item -LiteralPath 'C:\Windows\System32\Sysprep\Panther' -Recurse -Force -ErrorAction SilentlyContinue

# Automatic BitLocker device encryption blocks Sysprep, and an encrypted lab VM only ever asks for a recovery key after a restore.
New-Item -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\BitLocker' -Force | Out-Null
New-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\BitLocker' -Name PreventDeviceEncryption -Value 1 -PropertyType DWord -Force | Out-Null

# /shutdown powers the VM off when it is done, which ends this session; the host waits for the VM to stop.
$p = Start-Process -FilePath "$env:SystemRoot\System32\Sysprep\sysprep.exe" -ArgumentList '/generalize', '/oobe', '/shutdown', '/quiet' -Wait -PassThru
if ($p.ExitCode -ne 0) { throw "sysprep exited with code $($p.ExitCode)" }
Write-Output "sysprep finished; the VM is shutting down"
