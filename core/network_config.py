"""
core/network_config.py - guest networking, all over PowerShell Direct.

Topology (nothing here touches the host's network):

    host ── Default Switch ── [Uplink]  AcmeRtr01  [Lab] ── AcmeBusiness (PRIVATE) ── DC, workstations
                              (DHCP, NAT'd by the host)   (192.168.4.1/24, RRAS NAT)

NICs are identified by the name Hyper-V gave them ("Lab" / "Uplink"); the guest
renames its adapters to match using Hyper-V consistent device naming.

The PowerShell itself lives in scripts/guest/ and scripts/probes/ (see utils/ps_scripts.py).
"""
from config_loader import get_network_config, get_router_name, get_dc_name
from core.hyperv_manager import run_in_vm, run_in_vm_output, reboot_vm
from utils.logger import get_logger
from utils.ps_scripts import render

log = get_logger("network_config")

ROUTER_VM = get_router_name()   # AcmeRtr01
DC_VM     = get_dc_name()       # AcmePDC01


def _prefix_len(subnet: str) -> str:
    return subnet.split("/")[1] if "/" in subnet else "24"


def configure_router():
    """Stage 1 (NICs, addresses, Routing role) -> reboot if the role asks -> stage 2 (RRAS NAT + uplink proof)."""
    log.info("[NET] Configuring router (Lab 192.168.4.1 + RRAS NAT to the Default Switch uplink)")
    net = get_network_config()
    prep = render("guest/router_prep", gateway=net.get("gateway", "192.168.4.1"),
                  prefix=_prefix_len(net.get("subnet", "192.168.4.0/24")))
    out = run_in_vm_output(ROUTER_VM, prep)
    if "NEEDS_REBOOT" in out:
        log.info("[NET] Routing role installed; restarting the router to finish it")
        reboot_vm(ROUTER_VM)
    run_in_vm(ROUTER_VM, render("guest/router_nat"))
    log.info("[NET] Router configured.")


def verify_router() -> str:
    """Read back what the router actually ended up with; raises if NAT or the uplink is not working."""
    out = run_in_vm_output(ROUTER_VM, render("probes/router_state"), retries=3, delay=10)
    log.info("[NET] Router state:\n" + out.strip())
    return out


def configure_domain_controller_network():
    log.info("[NET] Configuring DC network")
    net = get_network_config()
    run_in_vm(DC_VM, render("guest/dc_network", ip=net.get("dns_primary", "192.168.4.3"),
                            gateway=net.get("gateway", "192.168.4.1"),
                            prefix=_prefix_len(net.get("subnet", "192.168.4.0/24"))))
    log.info("[NET] DC network configured.")


def configure_workstation_network(vm_name):
    log.info(f"[NET] Setting {vm_name} to DHCP")
    run_in_vm(vm_name, render("guest/client_network"))
    log.info(f"[NET] {vm_name} set to DHCP.")


def renew_dhcp(vm_name):
    """Ask for a lease now (call once the DHCP server on the DC is up)."""
    run_in_vm(vm_name, render("guest/dhcp_renew"), retries=6, delay=15)


def configure_networking(workstations):
    log.info("========== NETWORK CONFIGURATION ==========")
    configure_router()
    configure_domain_controller_network()
    for ws in workstations:
        configure_workstation_network(ws)
    log.info("[NET] Network configuration complete.")
