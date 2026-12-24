"""
infrastructure/activation.py - activate the lab's evaluation Windows online.

Found live (2026-12-24): a fresh Windows 11 Enterprise Evaluation (26H2, build 26300.9457, the newest
Microsoft publishes) reads as EXPIRED right after install - license status 5, "grace time expired"
0xC004F009, no evaluation end date - even though it is valid.  It has simply not activated yet.  One
`slmgr /ato` from a VM that can reach the internet through the router returned "Product activated
successfully" and the status became 1 with 90 days.  An offline VM (a golden-image work VM) cannot do it,
which is why that ISO looked unusable there.

So the build now activates every lab VM at the end, `python main.py activate` does it for a lab that is
already built, and `verify` says what to do when a license is not in good standing.

It never changes a product key and never re-arms an evaluation (re-arming spends one of a limited
number of resets, and what to do about licensing is the owner's call).  It is best effort: with no
internet it only reports.
"""
from __future__ import annotations

from utils.logger import get_logger
from utils.ps_scripts import render

log = get_logger("activation")

GOOD = 1                        # LicenseStatus: licensed


def parse(text: str) -> dict:
    """The activation script's output -> {'status': int|None, 'grace_minutes': int|None, 'message': str}.  Pure."""
    kv = {}
    for line in (text or "").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep:
            kv[key] = value.strip()

    def number(name):
        try:
            return int(kv.get(name, ""))
        except ValueError:
            return None
    return {"status": number("license_status"), "grace_minutes": number("grace_minutes"), "message": kv.get("slmgr", "")}


def describe(vm: str, result: dict) -> str:
    """One line for a person.  Pure."""
    if result["status"] == GOOD:
        days = (result["grace_minutes"] or 0) // 1440
        return f"{vm}: activated" + (f" ({days} days of evaluation)" if days else "")
    msg = result["message"] or "no answer from the license service"
    return f"{vm}: NOT activated (license status {result['status']}): {msg}"


def activate(vm: str, run=None) -> dict:
    """Ask `vm` to activate.  Never raises: a VM that cannot be reached or activated is reported in the result."""
    from core.hyperv_manager import exec_in_vm
    run = run or (lambda name, script: exec_in_vm(name, script, return_output=True, timeout=240, quiet=True))
    try:
        result = parse(run(vm, render("guest/activate_windows")))
    except Exception as e:
        last = (str(e).strip().splitlines() or [repr(e)])[-1][:160]
        result = {"status": None, "grace_minutes": None, "message": f"could not run: {last}"}
    result["vm"] = vm
    result["ok"] = result["status"] == GOOD
    return result


def lab_vms() -> list[str]:
    from core.hyperv_manager import CORE_VMS
    return list(CORE_VMS)


def activate_all(names=None, run=None) -> list[dict]:
    """Activate each VM in turn and print what happened.  Best effort: returns the results, never raises."""
    results = []
    print("\n[Activation] Asking each lab Windows to activate online (an evaluation does this once it can reach the internet)")
    for vm in (names if names is not None else lab_vms()):
        r = activate(vm, run)
        results.append(r)
        print(f"[Activation] {describe(vm, r)}")
        log.info(f"[Activation] {describe(vm, r)}")
    print()
    return results


def apply_to_lab(facts: dict | None = None, run=None) -> int:
    """`python main.py activate`: activate the lab VMs that are built and RUNNING.  0 when every running one activated."""
    from core.preflight import host_facts
    facts = facts if facts is not None else host_facts()
    present = {v["Name"]: v for v in facts.get("vms", [])}
    running = [n for n in lab_vms() if present.get(n, {}).get("Owned") and present[n].get("State") == "Running"]
    for n in lab_vms():
        if n not in running:
            why = ("does not exist" if n not in present else "is not owned by this lab" if not present[n].get("Owned")
                   else f"is {present[n].get('State')}")
            print(f"  Note: {n} {why}, so it was skipped (start the lab first: python main.py start)")
    if not running:
        print("\n  ! No lab VM is running; nothing was changed.\n")
        return 1
    results = activate_all(running, run)
    return 0 if all(r["ok"] for r in results) else 1
