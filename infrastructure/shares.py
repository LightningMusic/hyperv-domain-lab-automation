from config_loader import get_admin_password, get_dc_name
from core.hyperv_manager import exec_in_vm

DC_VM = get_dc_name()
ADMIN_PASS = get_admin_password()


def _run_on_dc(ps_script, return_output=False):
    return exec_in_vm(DC_VM, f'$ErrorActionPreference = "Stop"\n{ps_script}', return_output=return_output)

def _parse_perm(s):
    identity,access=s.split(":"); return identity.strip(),access.strip()


def _to_local_home_path(remote_path):
    remote_root = f"\\\\{DC_VM}\\Users$"
    if remote_path.lower().startswith(remote_root.lower()):
        suffix = remote_path[len(remote_root):].lstrip("\\")
        return f"E:\\Users$\\{suffix}" if suffix else r"E:\Users$"
    return remote_path

def create_share(share_config):
    name=share_config["name"]; path=share_config["path"]
    identity,access=_parse_perm(share_config["share_permissions"])
    print(f"[SHARE] {name} at {path}")
    _run_on_dc(f"""
if(-not(Test-Path "{path}")){{New-Item -Path "{path}" -ItemType Directory -Force}}
if(-not(Get-SmbShare -Name "{name}" -EA SilentlyContinue)){{New-SmbShare -Name "{name}" -Path "{path}" -FullAccess "{identity}"}}
$acl=Get-Acl "{path}"
$rule=New-Object System.Security.AccessControl.FileSystemAccessRule("{identity}","{access}","ContainerInherit,ObjectInherit","None","Allow")
$acl.SetAccessRule($rule); Set-Acl "{path}" $acl
""")

def create_all_shares(config):
    shares=config.get("shared_folders",[])
    if not shares: print("[SHARE] No shares defined."); return
    print("\n[SHARE] Creating shared folders...\n")
    for s in shares: create_share(s)

def create_home_directories(config):
    homes=config.get("home_directories",[])
    if not homes: return
    print("\n[SHARE] Creating home directories...\n")
    for home in homes:
        username=home["user"]
        local_path=_to_local_home_path(home["path"])
        print(f"[HOME] {username}")
        _run_on_dc(f"""
if(-not(Test-Path "{local_path}")){{New-Item -Path "{local_path}" -ItemType Directory -Force}}
$acl=Get-Acl "{local_path}"
$rule=New-Object System.Security.AccessControl.FileSystemAccessRule("{username}","FullControl","ContainerInherit,ObjectInherit","None","Allow")
$acl.SetAccessRule($rule); Set-Acl "{local_path}" $acl
""")

_DATA_VOLUME_PS = r"""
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
"""


def ensure_data_volume():
    """Prepare the DC's first extra disk as E: (NTFS) so the shares have somewhere to live."""
    print("[SHARE] Preparing data volume E:")
    _run_on_dc(_DATA_VOLUME_PS)


def setup_shares(config):
    ensure_data_volume()
    create_all_shares(config); create_home_directories(config)
