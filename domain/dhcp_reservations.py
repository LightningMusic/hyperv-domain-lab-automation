from core.hyperv_manager import exec_in_vm
from utils.powershell_runner import run_ps
from config_loader import get_dhcp_config, get_dc_name, get_workstation_name, get_admin_password
from utils.logger import get_logger

log=get_logger("dhcp_reservations"); DC_VM=get_dc_name(); ADMIN_PASS=get_admin_password()

def _run_on_dc(ps):
    return exec_in_vm(DC_VM, ps, return_output=True)

def _scope_id(cfg):
    o=cfg.get("start_ip","192.168.4.100").split("."); return f"{o[0]}.{o[1]}.{o[2]}.0"

def create_reservation(scope_id,ip,mac,name,description=""):
    log.info(f"[DHCP-RES] {ip} -> {name}")
    _run_on_dc(f"""
$e=Get-DhcpServerv4Reservation -ScopeId "{scope_id}" -EA SilentlyContinue|Where-Object{{$_.IPAddress -eq "{ip}"}}
if(-not $e){{Add-DhcpServerv4Reservation -ScopeId "{scope_id}" -IPAddress "{ip}" -ClientId "{mac}" -Name "{name}" -Description "{description}"}}
""")

def configure_wins(primary):
    _run_on_dc(f"Set-DhcpServerv4OptionValue -OptionId 44 -Value {primary} -EA SilentlyContinue; Set-DhcpServerv4OptionValue -OptionId 46 -Value 8 -EA SilentlyContinue")

def _vm_mac(vm_name):
    """The MAC Hyper-V actually assigned to the VM's Lab NIC, as aa-bb-cc-dd-ee-ff."""
    raw = run_ps(f'(Get-VMNetworkAdapter -VMName "{vm_name}" -Name "Lab").MacAddress',
                 return_output=True, timeout=60)
    mac = (raw or "").strip().splitlines()[-1].replace("-", "").replace(":", "").upper()
    if len(mac) != 12:
        raise RuntimeError(f"Could not read the MAC address of {vm_name}: {raw!r}")
    return "-".join(mac[i:i+2] for i in range(0, 12, 2))

def configure_dhcp_reservations():
    # Servers and the router use static addresses, so they need no reservation.  Reserve
    # the address a DHCP *client* is expected to keep: the workstation, by its real MAC.
    cfg=get_dhcp_config(); sid=_scope_id(cfg)
    ws=get_workstation_name(); ip=cfg.get("start_ip","192.168.4.100")
    log.info("\n[DHCP-RES] Configuring reservations...\n")
    create_reservation(sid, ip, _vm_mac(ws), ws, "Lab workstation")
    log.info("\n[DHCP-RES] COMPLETE.\n")