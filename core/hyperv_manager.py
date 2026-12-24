"""
core/hyperv_manager.py
Hyper-V VM lifecycle for the ACME lab.  All paths, names and credentials come
from config_loader.

Containment rules (see core/ownership.py):
  * The lab lives on a PRIVATE switch: no host vNIC, no host IP, no host NAT,
    nothing bridged to a physical adapter.
  * Only the router VM reaches the internet, through its own second NIC
    ("Uplink") on Hyper-V's built-in Default Switch.
  * Every VM and switch is tagged in its Notes field and recorded in
    state/manifest.json; objects that are not ours are never touched.
  * Every file lives under the project folder.
"""
import os
import shutil
import time
import threading
from xml.sax.saxutils import escape as xml_escape

from config_loader import (
    get_lab_root, get_unattend_dir, get_server_iso, get_win11_iso,
    get_router_name, get_dc_name, get_workstation_name,
    get_internal_switch, get_uplink_switch_id, get_admin_password,
    get_vm_by_role, get_vms,
)
from core import ownership
from utils.powershell_runner import run_ps, run_ps_json, ps_quote
from utils.ps_scripts import render
from utils.logger import get_logger

log = get_logger("hyperv_manager")

LAB_ROOT       = get_lab_root()
UNATTEND_DIR   = get_unattend_dir()
SERVER_ISO     = get_server_iso()
WIN11_ISO      = get_win11_iso()
SWITCH_NAME    = get_internal_switch()
UPLINK_ID      = get_uplink_switch_id()
ROUTER_VM      = get_router_name()
DC_VM          = get_dc_name()
WORKSTATION_VM = get_workstation_name()

# The three VMs the core build stands up (PDC02 storage is wired in later).
CORE_VMS = (ROUTER_VM, DC_VM, WORKSTATION_VM)


# ── Validation ───────────────────────────────────────────────────────────────

def verify_environment():
    """Quick sanity check; the full read-only audit is core/preflight.py."""
    log.info("[VERIFY] Checking Hyper-V and install media")
    run_ps(r"""
$svc = Get-Service vmms -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne 'Running') { throw "vmms (Hyper-V Virtual Machine Management) is not running." }
Write-Output "Hyper-V OK"
""", timeout=60)
    verify_iso_files()
    log.info("[VERIFY] Environment OK")

verify_hyperv_installed = verify_environment  # alias


def verify_iso_files():
    for iso in (SERVER_ISO, WIN11_ISO):
        if not os.path.exists(iso):
            raise FileNotFoundError(f"ISO not found: {iso}  (see install_media/README.md)")
    log.info("ISOs verified.")


def create_lab_directory():
    ownership.assert_inside_project(LAB_ROOT)
    os.makedirs(LAB_ROOT, exist_ok=True)
    log.info(f"Lab directory ready: {LAB_ROOT}")


def create_unattend_directory():
    ownership.assert_inside_project(UNATTEND_DIR)
    os.makedirs(UNATTEND_DIR, exist_ok=True)


# ── Per-role install profile ─────────────────────────────────────────────────

def _install_profile(role: str):
    """(iso, unattend flavor, edition index inside install.wim)."""
    if role == "router":                       # Server Core: minimal attack surface
        return SERVER_ISO, "server", 1         # idx 1 = Standard Evaluation (Core)
    if role in ("domain_controller", "storage"):
        return SERVER_ISO, "server", 2         # idx 2 = Standard Evaluation (Desktop Experience)
    if role == "workstation":
        return WIN11_ISO, "client", 1          # idx 1 = Windows 11 Enterprise Evaluation
    raise ValueError(f"Unknown VM role: {role!r}")


def _role_of(vm_name: str) -> str:
    for vm in get_vms():
        if vm["name"] == vm_name:
            return vm["role"]
    raise ValueError(f"VM not in config: {vm_name}")


# ── Unattend answer file ─────────────────────────────────────────────────────

def _unattend_xml(computer_name: str, image_index: int, password: str | None = None) -> str:
    """UEFI/GPT unattended install + local Administrator, no OOBE prompts.
    `password` defaults to the lab's administrator password."""
    pw    = xml_escape(get_admin_password() if password is None else password)
    wcm   = 'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State"'
    ident = 'processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS"'
    return f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" {ident} {wcm}>
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" {ident} {wcm}>
      <DiskConfiguration>
        <Disk wcm:action="add">
          <DiskID>0</DiskID><WillWipeDisk>true</WillWipeDisk>
          <CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>260</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>3</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
          </ModifyPartitions>
        </Disk>
      </DiskConfiguration>
      <ImageInstall>
        <OSImage>
          <InstallFrom><MetaData wcm:action="add"><Key>/IMAGE/INDEX</Key><Value>{image_index}</Value></MetaData></InstallFrom>
          <InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo>
        </OSImage>
      </ImageInstall>
      <UserData><AcceptEula>true</AcceptEula></UserData>
    </component>
  </settings>
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" {ident} {wcm}>
      <ComputerName>{computer_name}</ComputerName>
      <TimeZone>UTC</TimeZone>
    </component>
    <component name="Microsoft-Windows-Deployment" {ident} {wcm}>
      <RunSynchronous>
        <RunSynchronousCommand wcm:action="add"><Order>1</Order><Path>net user administrator /active:yes</Path></RunSynchronousCommand>
      </RunSynchronous>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-International-Core" {ident} {wcm}>
      <InputLocale>en-US</InputLocale><SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage><UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Shell-Setup" {ident} {wcm}>
      <UserAccounts>
        <AdministratorPassword><Value>{pw}</Value><PlainText>true</PlainText></AdministratorPassword>
      </UserAccounts>
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideLocalAccountScreen>true</HideLocalAccountScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <NetworkLocation>Work</NetworkLocation>
        <ProtectYourPC>3</ProtectYourPC>
        <SkipMachineOOBE>true</SkipMachineOOBE>
        <SkipUserOOBE>true</SkipUserOOBE>
      </OOBE>
    </component>
  </settings>
</unattend>
"""


def _unattend_path(vm_name: str) -> str:
    return os.path.join(UNATTEND_DIR, vm_name, "autounattend.xml")


def write_unattend(vm_name: str, role: str, password: str | None = None, generalized: bool = False) -> str:
    """
    Write the answer file for one VM and return its path.  A VM built on a generalized golden
    image reads the same file on its first boot, but Windows looks for it under the name
    'unattend.xml' (the install-time name, 'autounattend.xml', only counts while Setup runs), so
    a copy under that name is written next to it.
    """
    _, _, idx = _install_profile(role)
    path = _unattend_path(vm_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    xml = _unattend_xml(vm_name, idx, password)
    with open(path, "w", encoding="utf-8") as f:
        f.write(xml)
    if generalized:
        with open(os.path.join(os.path.dirname(path), "unattend.xml"), "w", encoding="utf-8") as f:
            f.write(xml)
    log.info(f"Unattend written: {path}")
    return path


def generate_unattend_files(only=None):
    """
    Write an answer file for each of `only` (default: every core VM) that does not exist yet.
    The administrator password is in them, so they are gitignored, short-lived, and deleted
    again by finalize_install() once the VM is installed (an existing VM never gets one rewritten).
    """
    from core import golden
    create_unattend_directory()
    for vm in [n for n in (only or CORE_VMS) if not _vm_record(n)]:
        role = _role_of(vm)
        write_unattend(vm, role, generalized=golden.uses_image(role))


# IMAPI2FS cannot hand a stream to PowerShell directly, so a tiny C# helper copies the image
# stream to disk (scripts/host/build_unattend_iso.ps1).  The ISO carries Joliet names so
# Windows Setup finds a file called exactly 'autounattend.xml' at the root.
def _build_unattend_iso(vm_name: str, iso_out: str):
    stage_dir = os.path.dirname(_unattend_path(vm_name))
    ownership.assert_inside_project(stage_dir)
    ownership.assert_inside_project(iso_out)
    run_ps(render("host/build_unattend_iso", stage_dir=stage_dir, iso_path=iso_out), timeout=120)


# ── Lab switch ───────────────────────────────────────────────────────────────

def _switch_record(name: str):
    return run_ps_json(
        f'Get-VMSwitch -Name "{name}" -ErrorAction SilentlyContinue | '
        f'Select-Object Name, @{{N="SwitchType";E={{"$($_.SwitchType)"}}}}, '
        f'@{{N="Id";E={{"$($_.Id)"}}}}, '
        f'@{{N="Owned";E={{{ownership.ps_switch_owned()}}}}}',
        timeout=60)


def create_lab_switch():
    """Create the lab's PRIVATE switch (no host vNIC, no host IP)."""
    ownership.assert_switch_allowed(SWITCH_NAME)
    existing = _switch_record(SWITCH_NAME)
    if existing:
        if not existing.get("Owned"):
            raise ownership.OwnershipError(
                f"A switch named '{SWITCH_NAME}' already exists and is not owned by this lab; refusing to use it.")
        if existing.get("SwitchType") != "Private":
            raise ownership.OwnershipError(
                f"Switch '{SWITCH_NAME}' exists as {existing.get('SwitchType')}, not Private; "
                f"run 'destroy' and rebuild.")
        log.info(f"[SWITCH] Private switch exists: {SWITCH_NAME}")
        # Owned by manifest GUID even if a host reboot cleared its Notes: put the tag back.
        run_ps(f'Set-VMSwitch -Name "{SWITCH_NAME}" -Notes "{ownership.note("switch")}"', timeout=60)
        ownership.record("switch", SWITCH_NAME, type="Private", id=str(existing.get("Id", "")).lower())
        return
    log.info(f"[SWITCH] Creating PRIVATE switch: {SWITCH_NAME}")
    sid = run_ps(f'$sw = New-VMSwitch -Name "{SWITCH_NAME}" -SwitchType Private -Notes "{ownership.note("switch")}"; '
                 f'"$($sw.Id)"', return_output=True, timeout=120)
    ownership.record("switch", SWITCH_NAME, type="Private", id=(sid or "").strip().splitlines()[-1].lower())
    log.info(f"[SWITCH] Created: {SWITCH_NAME}")


# ── VM creation ──────────────────────────────────────────────────────────────

def _vm_record(name: str):
    return run_ps_json(
        f'Get-VM -Name "{name}" -ErrorAction SilentlyContinue | '
        f'Select-Object Name, @{{N="State";E={{"$($_.State)"}}}}, '
        f'@{{N="Owned";E={{{ownership.ps_owned()}}}}}',
        timeout=60)


def vm_record(name: str):
    """{'Name','State','Owned'} for one VM, or None.  `Owned` is computed on the host."""
    return _vm_record(name)


def _cred_block(user: str = "Administrator"):
    return f"""
$sp   = ConvertTo-SecureString {ps_quote(get_admin_password())} -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential ({ps_quote(user)}, $sp)"""


def _vm_has_matching_data_disk(name: str, disk_prefix: str) -> bool:
    ps = f"""
$match = Get-VMHardDiskDrive -VMName "{name}" -ErrorAction SilentlyContinue |
    Where-Object {{ [System.IO.Path]::GetFileName($_.Path).StartsWith("{disk_prefix}", [System.StringComparison]::OrdinalIgnoreCase) }} |
    Select-Object -First 1
if ($match) {{ "True" }} else {{ "False" }}
"""
    out = run_ps(ps, return_output=True, timeout=60) or "False"
    return "True" in out


def _ensure_vhd_file(disk_path: str, size_gb: int):
    ownership.assert_inside_project(disk_path)
    run_ps(f"""
$diskPath = "{disk_path}"
if (-not (Test-Path $diskPath)) {{
    New-VHD -Path $diskPath -SizeBytes {size_gb}GB -Dynamic | Out-Null
    Write-Output "Disk created: $diskPath"
}} else {{
    Write-Output "Disk file exists: $diskPath"
}}
""", timeout=120)


def _attach_vm_disk(name: str, disk_path: str):
    run_ps(f"""
$vmName = "{name}"
$diskPath = "{disk_path}"

if (-not (Get-VM -Name $vmName -ErrorAction SilentlyContinue)) {{
    throw "VM not found: $vmName"
}}

$existing = Get-VMHardDiskDrive -VMName $vmName -ErrorAction SilentlyContinue |
    Where-Object {{ $_.Path -eq $diskPath }} |
    Select-Object -First 1
if ($existing) {{
    Write-Output "Disk already attached: $diskPath"
    exit
}}

$lastError = $null
for ($attempt = 1; $attempt -le 5; $attempt++) {{
    try {{
        Add-VMHardDiskDrive -VMName $vmName -Path $diskPath -ErrorAction Stop
        Write-Output "Disk attached: $diskPath"
        exit
    }} catch {{
        $lastError = $_

        $attachedNow = Get-VMHardDiskDrive -VMName $vmName -ErrorAction SilentlyContinue |
            Where-Object {{ $_.Path -eq $diskPath }} |
            Select-Object -First 1
        if ($attachedNow) {{
            Write-Output "Disk already attached after retry: $diskPath"
            exit
        }}

        if ($attempt -eq 5) {{
            throw
        }}

        Start-Sleep -Seconds (2 * $attempt)
    }}
}}

throw $lastError
""", timeout=180)


def _ensure_vm_data_disk(name: str, disk_path: str, size_gb: int):
    disk_dir = os.path.dirname(disk_path)
    disk_name = os.path.basename(disk_path)
    disk_stem, disk_ext = os.path.splitext(disk_name)

    if _vm_has_matching_data_disk(name, disk_stem):
        log.info(f"[VM] Matching data disk already attached for {name}: {disk_stem}")
        return

    candidates = [disk_path]
    for i in range(1, 6):
        candidates.append(os.path.join(disk_dir, f"{disk_stem}_retry{i}{disk_ext}"))

    last_error = None
    for candidate in candidates:
        if _vm_has_matching_data_disk(name, disk_stem):
            log.info(f"[VM] Matching data disk already attached for {name}: {disk_stem}")
            return

        _ensure_vhd_file(candidate, size_gb)
        try:
            _attach_vm_disk(name, candidate)
            if candidate != disk_path:
                log.warning(f"[VM] Attached recovery disk for {name}: {candidate}")
            return
        except RuntimeError as exc:
            last_error = exc
            msg = str(exc)
            is_lock_error = "0x80070020" in msg or "being used by another process" in msg
            if not is_lock_error:
                raise
            log.warning(f"[VM] Disk path locked for {name}, trying next candidate: {candidate}")

    raise RuntimeError(f"Unable to attach any data disk for {name}. Last error: {last_error}")


def create_vm(vm: dict):
    """
    Create one lab VM.  With golden images enabled it is built on a differencing disk over the
    golden image for its role (core/golden.py), if the lab uses an image for that role; otherwise
    Windows is installed from the ISO.
    """
    from core import golden
    key = golden.key_for_role(vm.get("role", "")) if golden.enabled() else None
    parent = str(golden.require_ready(key)) if key else None
    create_vm_from(vm, parent_vhd=parent, golden_key=key)


def create_vm_from(vm: dict, parent_vhd: str | None = None, golden_key: str | None = None,
                   password: str | None = None):
    """
    Create one Gen2 VM, tagged and recorded.  Idempotent: an existing VM that carries our tag is
    left alone; one that does not is never touched (OwnershipError).

    parent_vhd  build the system disk as a differencing disk on this golden image (no install ISO)
    password    administrator password for the answer file (default: the lab's)
    vm["network"]  the switch to connect to; None leaves the VM disconnected (golden-image work)
    """
    name = vm["name"]
    ownership.assert_vm_allowed(name)

    existing = _vm_record(name)
    if existing:
        if not existing.get("Owned"):
            raise ownership.OwnershipError(
                f"A VM named '{name}' already exists and is not owned by this lab; refusing to touch it.")
        log.info(f"[SKIP] VM already exists (ours): {name}")
        return

    role = vm.get("role", "")
    iso, flavor, _ = _install_profile(role)
    ram  = int(vm.get("ram_gb", 2)) * 1024
    disk = int(vm.get("disk_gb", 60))
    cpu  = int(vm.get("cpu", 1))
    sw   = vm.get("network", SWITCH_NAME)

    vm_path  = os.path.join(LAB_ROOT, name)
    vhd_path = os.path.join(vm_path, f"{name}.vhdx")
    iso_out  = os.path.join(vm_path, f"{name}_unattend.iso")
    ownership.assert_inside_project(vm_path)
    os.makedirs(vm_path, exist_ok=True)

    if password is not None or not os.path.exists(_unattend_path(name)):
        create_unattend_directory()
        write_unattend(name, role, password, generalized=parent_vhd is not None)
    _build_unattend_iso(name, iso_out)

    # Only the router gets the second (Uplink) NIC (a golden-image work VM never does, whatever its
    # install profile); only Windows 11 needs Secure Boot + a TPM 2.0.
    uplink_nic = render("host/create_vm_uplink_nic", uplink_id=UPLINK_ID) if vm.get("uplink", role == "router") else ""
    vtpm = render("host/create_vm_vtpm") if flavor == "client" else ""
    if parent_vhd:
        ownership.assert_inside_project(parent_vhd)
        disk_setup = render("host/create_vm_disk_diff", parent=parent_vhd)
        media = render("host/create_vm_media_answer_only", unattend_iso=iso_out)
    else:
        disk_setup = render("host/create_vm_disk_new", disk_size=f"{disk}GB")
        media = render("host/create_vm_media_install", install_iso=iso, unattend_iso=iso_out)

    ps = render("host/create_vm", name=name, vm_path=vm_path, vhd_path=vhd_path,
                disk=disk_setup.strip(), ram=f"{ram}MB", cpu=cpu,
                switch_arg=f'-SwitchName "{sw}"' if sw else "",
                notes=ownership.note("vm"), uplink_nic=uplink_nic, tpm=vtpm, media=media.strip())
    # Generous: Hyper-V's management service was seen stalling for ~3 minutes on a busy host, and a
    # timeout here would leave a half-built VM that has no ownership tag yet.
    run_ps(ps, timeout=900)
    info = {"path": vm_path, "vhd": vhd_path, "role": role}
    if golden_key:
        info["golden"] = golden_key
    ownership.record("vm", name, **info)

    for i, size in enumerate(vm.get("additional_disks_gb", []), 1):
        dp = os.path.join(vm_path, f"{name}_data{i}.vhdx")
        _ensure_vm_data_disk(name, dp, size)


def create_router_vm():
    create_vm(get_vm_by_role("router"))

def create_domain_controller_vm():
    create_vm(get_vm_by_role("domain_controller"))

def create_workstation_vm():
    create_vm(get_vm_by_role("workstation"))


# ── Start VMs ─────────────────────────────────────────────────────────────────

def _send_boot_keypress(vm_name: str, seconds: int = 20):
    """
    Gen2 Windows media boots through 'Press any key to boot from CD or DVD'.
    On an unattended VM nobody is there to press it, so the VM would fall
    through to the empty disk and never install.  Send Enter through the
    Hyper-V keyboard for a few seconds right after power-on.  Enter, not Space: some media then show
    a "Windows Boot Manager" menu whose auto-select timer a Space press CANCELS (seen live: the VM
    waited at "Windows Setup [EMS Enabled]" for Enter indefinitely), while Enter selects the entry.
    """
    run_ps(render("host/boot_keypress", vm_name=vm_name, seconds=seconds), timeout=seconds + 60)


def start_vm(name: str, first_boot: bool = False):
    ownership.assert_vm_allowed(name)
    rec = _vm_record(name)
    if not rec:
        raise RuntimeError(f"VM not found: {name}")
    if not rec.get("Owned"):
        raise ownership.OwnershipError(f"VM '{name}' is not owned by this lab; refusing to start it.")
    if rec.get("State") == "Running":
        log.info(f"Already running: {name}")
        return
    # Only answer "Press any key to boot from DVD" while install media is actually
    # mounted.  Once an install has finished the media is ejected (finalize_install),
    # so restarting an installed VM can never boot back into Setup and wipe the disk.
    media = run_ps(f'@(Get-VMDvdDrive -VMName "{name}" | Where-Object {{ $_.Path }}).Count',
                   return_output=True, timeout=60)
    install_media_mounted = (media or "0").strip().splitlines()[-1] not in ("0", "")
    # A VM built on a golden image has only the answer-file ISO: there is no installer to wake up.
    from_golden = bool(ownership.entries().get(f"vm:{name}", {}).get("golden"))
    log.info(f"Starting: {name}")
    run_ps(f'Start-VM -Name "{name}"', timeout=120)
    if first_boot and install_media_mounted and not from_golden:
        _boot_installer(name)


def _system_disk_bytes(name: str) -> int:
    """Size on disk of the VM's first virtual disk file (a dynamic disk grows as Setup writes to it)."""
    out = run_ps(f'$d = Get-VMHardDiskDrive -VMName "{name}" | Select-Object -First 1; (Get-Item -LiteralPath $d.Path).Length',
                 return_output=True, quiet=True, timeout=60)
    return int((out or "0").strip().splitlines()[-1])


def _boot_installer(name: str, attempts: int = 3, key_seconds: int = 45, wait_seconds: int = 420, poll: int = 15,
                    grow_bytes: int = 100 * 1024 * 1024, disk_bytes=None, press=None, restart=None,
                    sleep=None, now=None) -> None:
    """
    Get Windows Setup running: answer "press any key to boot from DVD", then CHECK that it worked.

    The prompt only waits a few seconds.  On a loaded host (Hyper-V's management service can stall for
    minutes) the key presses can land before the firmware shows it or after it has gone; the VM then
    falls through to Hyper-V's "The boot loader failed" screen and sits idle forever.  Setup is
    running once the system disk has grown, so: press, watch the disk, and if nothing is written for
    `wait_seconds` power-cycle the VM (it has no operating system yet, so nothing can be lost) and try
    again, up to `attempts` times.
    """
    disk_bytes = disk_bytes or _system_disk_bytes
    press = press or (lambda n: _send_boot_keypress(n, seconds=key_seconds))
    restart = restart or (lambda n: run_ps(f'Stop-VM -Name "{n}" -TurnOff -Force; Start-VM -Name "{n}"', timeout=180))
    sleep, now = sleep or time.sleep, now or time.time
    ownership.assert_vm_allowed(name)
    for attempt in range(1, attempts + 1):
        base = disk_bytes(name)
        press(name)
        deadline = now() + wait_seconds
        while now() < deadline:
            if disk_bytes(name) - base >= grow_bytes:
                log.info(f"[BOOT] {name}: Windows Setup is running (attempt {attempt})")
                return
            sleep(poll)
        if attempt < attempts:
            log.warning(f"[BOOT] {name}: Setup has not started writing to the disk (the 'press any key' prompt was probably "
                        f"missed); power-cycling the VM and trying again ({attempt}/{attempts})")
            restart(name)
    raise RuntimeError(f"{name}: Windows Setup did not start after {attempts} attempts. Open the VM's console in Hyper-V "
                       "Manager: 'The boot loader failed' means the install ISO did not boot (is the file intact?).")


def finalize_install(vm_name: str):
    """The OS is installed: eject the Windows ISO and the answer-file ISO from one of OUR VMs."""
    ownership.assert_vm_allowed(vm_name)
    rec = _vm_record(vm_name)
    if not rec or not rec.get("Owned"):
        raise ownership.OwnershipError(f"VM '{vm_name}' is not owned by this lab; refusing to modify it.")
    run_ps(f'Get-VMDvdDrive -VMName "{vm_name}" | Where-Object {{ $_.Path }} | Set-VMDvdDrive -Path $null',
           timeout=120)
    log.info(f"[MEDIA] Ejected install media from {vm_name}")
    remove_install_secrets(vm_name)


def remove_install_secrets(vm_name: str):
    """Delete the answer file and the answer-file ISO (both hold the administrator password)."""
    iso = os.path.join(LAB_ROOT, vm_name, f"{vm_name}_unattend.iso")
    xml_dir = os.path.join(UNATTEND_DIR, vm_name)
    for path in (iso, xml_dir):
        ownership.assert_inside_project(path)
    if os.path.isfile(iso):
        os.remove(iso)
    if os.path.isdir(xml_dir):
        shutil.rmtree(xml_dir, ignore_errors=True)
    log.info(f"[MEDIA] Removed the answer file and answer-file ISO for {vm_name}")


def start_all_vms(first_boot: bool = True, names=None):
    """Start the VMs together: each one may wait minutes for its installer to begin (see _boot_installer)."""
    vms, errors, lock = list(names or CORE_VMS), {}, threading.Lock()

    def go(vm):
        try:
            start_vm(vm, first_boot=first_boot)
        except Exception as e:
            with lock:
                errors[vm] = e

    threads = [threading.Thread(target=go, args=(v,), daemon=True) for v in vms]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise RuntimeError("could not start: " + "; ".join(f"{v}: {e}" for v, e in errors.items()))


# ── PowerShell Direct ─────────────────────────────────────────────────────────
# PowerShell Direct talks to the guest over VMBus: it needs no network, which is
# what lets the lab stay on a private switch.

def _direct_script(vm_name: str, command: str, user: str = "Administrator") -> str:
    return f"""
{_cred_block(user)}
Invoke-Command -VMName "{vm_name}" -Credential $cred -ScriptBlock {{
{command}
}} -ErrorAction Stop
"""


# A domain controller has no local account database: once it is promoted, the
# built-in Administrator is a DOMAIN account and PowerShell Direct rejects the
# bare name ("The credential is invalid").  We learn which form a VM needs by
# trying, and remember it for the rest of the run.
_DOMAIN_ACCOUNT_VMS: set = set()


def _credential_users(vm_name: str) -> list:
    from config_loader import get_domain_config
    local = "Administrator"
    domain = f"{get_domain_config()['netbios']}\\Administrator"
    return [domain, local] if vm_name in _DOMAIN_ACCOUNT_VMS else [local, domain]


def exec_in_vm(vm_name: str, command: str, return_output: bool = False, timeout=None, quiet: bool = False):
    """
    Run a script block inside a lab VM over PowerShell Direct - ONE attempt, no
    retry loop (callers that need to wait for a guest use run_in_vm below).
    Falls back between the local and domain form of the Administrator account.
    """
    ownership.assert_vm_allowed(vm_name)
    users = _credential_users(vm_name)
    for i, user in enumerate(users):
        try:
            out = run_ps(_direct_script(vm_name, command, user), return_output=return_output,
                         timeout=timeout, quiet=quiet)
            if "\\" in user:
                _DOMAIN_ACCOUNT_VMS.add(vm_name)
            else:
                _DOMAIN_ACCOUNT_VMS.discard(vm_name)
            return out
        except RuntimeError as e:
            if "credential is invalid" in str(e).lower() and i < len(users) - 1:
                log.info(f"[PSdirect] {vm_name}: '{user}' rejected, trying '{users[i + 1]}'")
                continue
            raise


def run_in_vm(vm_name: str, command: str, retries: int = 12, delay: int = 20):
    for attempt in range(1, retries + 1):
        try:
            exec_in_vm(vm_name, command); return
        except Exception as e:
            log.warning(f"[PSdirect {attempt}/{retries}] {vm_name}: {e}")
            time.sleep(delay)
    raise RuntimeError(f"Could not exec in {vm_name} after {retries} retries")

run_command_in_vm = run_in_vm  # alias


def run_in_vm_output(vm_name: str, command: str, retries: int = 12, delay: int = 20) -> str:
    for attempt in range(1, retries + 1):
        try:
            return exec_in_vm(vm_name, command, return_output=True) or ""
        except Exception as e:
            log.warning(f"[PSdirect {attempt}/{retries}] {vm_name}: {e}")
            time.sleep(delay)
    raise RuntimeError(f"Could not exec in {vm_name} after {retries} retries")


# ── Install detection ─────────────────────────────────────────────────────────
# The only reliable "install finished" signal is the guest itself: once
# PowerShell Direct answers with the computer name set by the unattend file,
# Setup, specialize and OOBE are all done.

def is_windows_installed(vm_name: str) -> bool:
    rec = _vm_record(vm_name)
    if not rec or rec.get("State") != "Running":
        return False
    try:
        out = exec_in_vm(vm_name, "$env:COMPUTERNAME", return_output=True, timeout=60)
        return bool(out) and out.strip().lower() == vm_name.lower()
    except Exception:
        return False


def _guest_boot_time(vm_name: str):
    try:
        out = exec_in_vm(vm_name, render("probes/boot_time"), return_output=True, timeout=60)
        return out.strip() or None
    except Exception:
        return None


def reboot_vm(vm_name: str, timeout_minutes: int = 15, poll: int = 10):
    """
    Cleanly restart one of OUR VMs and wait until the guest has genuinely
    come back (its boot time changed and PowerShell Direct answers again).
    Role installs (Routing, AD DS ...) finish their servicing during this reboot.
    """
    ownership.assert_vm_allowed(vm_name)
    rec = _vm_record(vm_name)
    if not rec or not rec.get("Owned"):
        raise ownership.OwnershipError(f"VM '{vm_name}' is not owned by this lab; refusing to restart it.")
    before = _guest_boot_time(vm_name)
    log.info(f"[REBOOT] Restarting {vm_name} (boot time before: {before})")
    # -Type Reboot is a clean, guest-initiated restart (pending servicing finishes, the registry and
    # the AD database are flushed).  Without it Restart-VM RESETS the VM like a power cycle; the guest
    # logs "rebooted without cleanly shutting down" (Kernel-Power 41), and a change made seconds
    # earlier can be lost.  There is deliberately no fallback to a reset: a guest that will not
    # restart cleanly is for a person to look at (the wait below times out).
    run_ps(f'Restart-VM -Name "{vm_name}" -Type Reboot -Force', timeout=300)

    deadline = time.time() + timeout_minutes * 60
    while time.time() < deadline:
        time.sleep(poll)
        now = _guest_boot_time(vm_name)
        if now and now != before:
            log.info(f"[REBOOT] {vm_name} is back up (boot time {now})")
            return
    raise TimeoutError(f"{vm_name} did not come back within {timeout_minutes}m after restart")


def wait_for_install(vm_name: str, timeout_minutes: int = 120, poll: int = 30) -> bool:
    deadline = time.time() + timeout_minutes * 60
    last     = None
    log.info(f"[WAIT] Monitoring OS install: {vm_name} (timeout: {timeout_minutes}m)")

    while time.time() < deadline:
        try:
            installed = is_windows_installed(vm_name)
        except Exception as e:
            log.warning(f"[WAIT] Detection error {vm_name}: {e}")
            installed = False

        if installed != last:
            log.info(f"[STATUS] {vm_name}: {'INSTALLED' if installed else 'INSTALLING'}")
            last = installed

        if installed:
            finalize_install(vm_name)
            return True
        time.sleep(poll)

    raise TimeoutError(f"Timeout ({timeout_minutes}m) waiting for {vm_name} OS install")

wait_for_vm_install = wait_for_install  # alias


def wait_for_all_installs(timeout_minutes: int = 120, names=None):
    """Wait for the given VMs (default: all core VMs) to finish OS install in parallel."""
    vms    = list(names or CORE_VMS)
    errors = {}
    lock   = threading.Lock()

    def _wait(vm_name):
        try:
            wait_for_install(vm_name, timeout_minutes=timeout_minutes)
        except Exception as e:
            with lock:
                errors[vm_name] = e

    log.info(f"[WAIT] Monitoring parallel OS installs: {vms}")
    threads = [threading.Thread(target=_wait, args=(v,), daemon=True) for v in vms]
    for t in threads: t.start()
    for t in threads: t.join()

    if errors:
        msgs = "; ".join(f"{v}: {e}" for v, e in errors.items())
        raise RuntimeError(f"OS install failed: {msgs}")
    log.info("[WAIT] All VMs installed")


# ── Post-install validation ───────────────────────────────────────────────────
# (AD, DHCP and domain join live in domain/ and infrastructure/; they are not
#  duplicated here.)

def parse_license(output: str) -> dict:
    """'1|259200|Windows(R), ServerStandardEval edition' -> {status, grace_minutes, name, ok, in_grace}.
    LicenseStatus 1 = licensed (an evaluation that has activated, inside its period).
    2 = out-of-box grace: a fresh evaluation that has not reached the internet to activate yet (about
    10 days to do so); fine, and normal for an offline VM, so `in_grace` is True while time remains.
    Anything else (5 = notification mode) means Windows will nag and, for evaluations, shut itself
    down about hourly.  That is a really expired evaluation, OR a Windows 11 evaluation that has not
    activated yet (it has no out-of-box grace, so it reads as 5 with no end date until `slmgr /ato`
    succeeds online; see infrastructure/activation.py)."""
    line = (output or "").strip().splitlines()[-1] if (output or "").strip() else ""
    status, _, rest = line.partition("|")
    grace, _, name = rest.partition("|")
    try:
        status_i, grace_i = int(status), int(grace or 0)
    except ValueError:
        return {"status": None, "grace_minutes": None, "name": line, "ok": False, "in_grace": False}
    return {"status": status_i, "grace_minutes": grace_i, "name": name.strip(), "ok": status_i == 1,
            "in_grace": status_i == 2 and grace_i > 0}


def license_state(vm_name: str) -> dict:
    return parse_license(exec_in_vm(vm_name, render("probes/license"), return_output=True, timeout=90))


def license_problems(vm_names=None) -> list:
    """One human-readable line per VM whose Windows license is not in good standing."""
    problems = []
    for vm in (vm_names or CORE_VMS):
        try:
            s = license_state(vm)
        except Exception as e:
            problems.append(f"{vm}: could not read license state ({str(e).strip().splitlines()[-1][:120]})")
            continue
        if not (s["ok"] or s.get("in_grace")):          # out-of-box grace = not activated yet, not expired
            problems.append(f"{vm}: Windows license is NOT in good standing (status {s['status']}, {s['name']}). "
                            f"A fresh Windows 11 evaluation reads like this until it has activated online: run "
                            f"'python main.py activate' with the lab running. If that does not fix it the evaluation really has "
                            f"expired (the VM then shuts down about every hour) and you need a newer evaluation ISO "
                            f"(see install_media/README.md).")
    return problems

def verify_environment_post():
    log.info("[VERIFY] Post-install validation")
    checks = [("Domain","Get-ADDomain"),("DHCP","Get-DhcpServerv4Scope"),
              ("Users","Get-ADUser -Filter *"),("Shares","Get-SmbShare")]
    for name, cmd in checks:
        try:
            run_in_vm(DC_VM, cmd)
            log.info(f"[PASS] {name}")
        except Exception as e:
            raise RuntimeError(f"[FAIL] {name}: {e}")
