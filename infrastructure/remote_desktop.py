"""
infrastructure/remote_desktop.py - turn Remote Desktop on, as the config's "remote_desktop" section asks.

    "remote_desktop": { "enable": true, "roles": ["domain_controller", "workstation"] }

The section used to be read by nothing, so RDP was never switched on.  For each listed machine the build
now: allows RDP connections, REQUIRES Network Level Authentication (so a user must authenticate before a
session is built; this is set here and does not depend on the security baseline), opens the built-in
"Remote Desktop" firewall rules, makes sure the service is running, and checks that something is
listening on port 3389.  `verify` checks the same things afterwards.

The ROUTER is never a target: it is the lab's only door to the outside (its Uplink NIC is on the
Default Switch), and RDP there would be reachable from that network.  The lab switch is Private, so the
host cannot reach these machines over the network either; Remote Desktop here is for connecting from one
lab machine to another (mstsc /v:AcmePDC01 from the workstation).  Only administrators may sign in until
someone is added to the local "Remote Desktop Users" group, which is a good first exercise.

Written and unit-tested; not yet run on real VMs.
"""
from __future__ import annotations

import config_loader as cl
from utils.logger import get_logger
from utils.ps_scripts import render

log = get_logger("remote_desktop")

ALLOWED_ROLES = ("domain_controller", "workstation")      # in the order they are done


def config() -> dict:
    """{'enable': bool, 'roles': [...]}."""
    return cl.get_remote_desktop_config()


def enabled() -> bool:
    return bool(config()["enable"])


def targets() -> list[str]:
    """Names of the VMs Remote Desktop is turned on for, in build order.  Pure."""
    roles = config()["roles"]
    out = []
    for role in ALLOWED_ROLES:
        vm = cl.get_vm_by_role(role)
        if role in roles and vm:
            out.append(vm["name"])
    return out


def is_listening(text: str) -> bool:
    """Did the enabling script report a listener on port 3389?  Pure."""
    for line in (text or "").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key == "rdp_listening":
            return value.strip().lower() == "true"
    return False


def configure_remote_desktop(run=None) -> None:
    """Turn Remote Desktop on for every target.  Idempotent.  `run(vm, script)` returns the script's output."""
    if not enabled():
        print("[RDP] Disabled in the config ('remote_desktop.enable'); skipped.")
        return
    from core.hyperv_manager import exec_in_vm
    run = run or (lambda vm, script: exec_in_vm(vm, script, return_output=True, timeout=300))
    print("\n[RDP] Remote Desktop")
    for vm in targets():
        print(f"[RDP] Turning it on in {vm} (Network Level Authentication required)")
        if not is_listening(run(vm, render("guest/rdp_enable"))):
            raise RuntimeError(f"Remote Desktop was switched on in {vm}, but nothing is listening on port 3389 after 30 seconds. "
                               "Check the 'Remote Desktop Services' service and the firewall rules in that VM.")
        log.info(f"[RDP] {vm}: on, listening on 3389")
    print("[RDP] Done.\n")
