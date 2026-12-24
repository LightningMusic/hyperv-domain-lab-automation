"""
core/teardown.py - remove the lab, touching ONLY what this tool owns.

A VM or switch is removed only if BOTH hold:
  * its name is defined in this lab's config (allowlist), and
  * its Hyper-V Notes field carries this lab's ownership tag.
Anything else with a matching name is reported and left alone.  Files are only
deleted from inside the project folder.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from config_loader import get_lab_root, get_unattend_dir, get_internal_switch
from core.labs import rel
from core import ownership
from core.preflight import host_facts
from utils.powershell_runner import run_ps, run_ps_json
from utils.logger import get_logger
from utils.ps_scripts import render

log = get_logger("teardown")


def build_plan(facts: dict | None = None, folder_exists=None) -> dict:
    """What a teardown would do, as data.  Read-only."""
    facts = facts if facts is not None else host_facts()
    folder_exists = folder_exists or (lambda p: Path(p).is_dir())
    present = {v["Name"]: v for v in facts["vms"]}
    switches = {s["Name"]: s for s in facts["switches"]}

    plan = {"vms": [], "switches": [], "skipped": [], "ghosts": [], "leftovers": []}
    for name in ownership.allowed_vm_names():          # the lab's VMs, and any leftover golden-image work VM
        if name in present:
            if present[name].get("Owned"):
                plan["vms"].append(name)
            else:
                plan["skipped"].append(f"VM {name}: exists but is not owned by this lab - left alone")
        elif any(r["Name"] == name for r in facts["registered"]):
            plan["ghosts"].append(name)
        elif folder_exists(Path(get_lab_root()) / name):
            # A lab VM that is already gone (an earlier teardown stopped half way) but whose folder is not.
            # Only for an allowlisted name with NO VM or VM record of that name, so nobody else's disk is ever in here.
            plan["leftovers"].append(name)

    sw = get_internal_switch()
    if sw in switches:
        if switches[sw].get("Owned"):
            plan["switches"].append(sw)
        else:
            plan["skipped"].append(f"Switch {sw}: exists but is not owned by this lab - left alone")
    return plan


def print_plan(plan: dict) -> None:
    print("\n  Teardown plan (only objects tagged '%s' are removed):" % ownership.tag())
    for v in plan["vms"]:
        print(f"    - remove VM        {v}")
    for s in plan["switches"]:
        print(f"    - remove switch    {s}")
    for name in plan.get("leftovers", []):
        print(f"    - delete leftover  {Path(get_lab_root()) / name}  (this lab VM no longer exists; only its files remain)")
    print(f"    - delete VM files  under {get_lab_root()}  (this lab's VM disks only, inside the project; the folder itself "
          "only if nothing else is left in it)")
    print(f"    - delete generated {get_unattend_dir()}  (this lab's answer files)")
    print(f"    - clear            {rel(ownership.manifest_file())}, the build checkpoint and the generated lab passwords")
    print("    - keep             golden images (they are reusable; remove one with 'python main.py golden delete KEY')")
    for line in plan["skipped"]:
        print(f"    ! {line}")
    for g in plan["ghosts"]:
        print(f"    ! {g}: broken VM record - run 'python main.py doctor' to clear it")
    if not (plan["vms"] or plan["switches"] or plan.get("leftovers")):
        print("    (no lab VMs or switches present)")
    print()


def _remove_vm(name: str) -> None:
    ownership.assert_vm_allowed(name)
    rec = run_ps_json(f'Get-VM -Name "{name}" -ErrorAction SilentlyContinue | '
                      f'Select-Object Name, @{{N="Owned";E={{{ownership.ps_owned()}}}}}, '
                      f'@{{N="Disks";E={{@($_.HardDrives.Path)}}}}', timeout=60)
    if not rec:
        return
    if not rec.get("Owned"):
        raise ownership.OwnershipError(f"VM '{name}' lost its ownership tag; refusing to remove it.")
    disks = rec.get("Disks") or []
    disks = disks if isinstance(disks, list) else [disks]

    run_ps(f'$vm = Get-VM -Name "{name}"; if ($vm.State -ne "Off") {{ Stop-VM -Name "{name}" -TurnOff -Force }}; '
           f'Remove-VM -Name "{name}" -Force', timeout=180)
    ownership.forget("vm", name)
    log.info(f"[TEARDOWN] Removed VM {name}")

    lab_root = Path(get_lab_root()).resolve()
    for d in disks:
        p = Path(d).resolve()
        try:
            p.relative_to(lab_root)
        except ValueError:
            log.warning(f"[TEARDOWN] Not deleting disk outside the lab folder: {p}")
            continue
        if p.exists():
            p.unlink()
            log.info(f"[TEARDOWN]   deleted disk {p.name}")

    vm_dir = lab_root / name
    if vm_dir.exists():
        ownership.assert_inside_project(vm_dir)
        shutil.rmtree(vm_dir, ignore_errors=True)


def _remove_switch(name: str) -> None:
    ownership.assert_switch_allowed(name)
    run_ps(f'Remove-VMSwitch -Name "{name}" -Force', timeout=120)
    ownership.forget("switch", name)
    log.info(f"[TEARDOWN] Removed switch {name}")


def _remove_leftover(name: str) -> None:
    """Delete the files of a lab VM that is already gone.  Exact allowlisted name, inside the lab folder, nothing else."""
    ownership.assert_vm_allowed(name)
    folder = Path(get_lab_root()) / name
    ownership.assert_inside_project(folder)
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
        log.info(f"[TEARDOWN] Deleted leftover files of {name}")


def _clean_generated(skipped_any: bool) -> None:
    unattend = Path(get_unattend_dir())
    for name in ownership.allowed_vm_names():
        d = unattend / name
        if d.exists():
            ownership.assert_inside_project(d)
            shutil.rmtree(d, ignore_errors=True)
    lab_root = Path(get_lab_root())
    if lab_root.exists() and not skipped_any:
        ownership.assert_inside_project(lab_root)
        if not any(lab_root.iterdir()):
            lab_root.rmdir()
    ownership.clear()
    from core import credentials
    credentials.clear()                      # the passwords belong to the lab that is now gone
    from utils.checkpoint import reset_state
    reset_state()


def teardown(dry_run: bool = False, assume_yes: bool = False, input_fn=input) -> dict:
    plan = build_plan()
    print_plan(plan)
    if dry_run:
        print("  Dry run: nothing was changed.\n")
        return plan
    leftovers = plan.get("leftovers", [])
    if not (plan["vms"] or plan["switches"] or leftovers):
        _clean_generated(skipped_any=bool(plan["skipped"]))
        return plan
    if not assume_yes:
        answer = input_fn(f"  Type '{ownership.tag()}' to confirm: ").strip()
        if answer != ownership.tag():
            print("  Cancelled. Nothing was changed.\n")
            return plan
    for name in plan["vms"]:
        _remove_vm(name)
    for name in plan["switches"]:
        _remove_switch(name)
    for name in leftovers:
        _remove_leftover(name)
    _clean_generated(skipped_any=bool(plan["skipped"]))
    print("  Lab removed.\n")
    return plan


# ── Re-adopting this lab's own switch after its Notes were cleared ───────────
# Hyper-V clears a virtual switch's Notes on a host reboot.  Builds made after the
# manifest started recording switch GUIDs are immune; this repairs older ones (and any
# lab whose manifest was lost) - but only when it is certain the switch is ours.

def plan_switch_adoption(info: dict | None) -> tuple[bool, str]:
    """May we re-adopt the untagged, same-name switch described by `info`?  Pure."""
    if not info:
        return False, "there is no such switch"
    if info.get("Owned"):
        return False, "it is already owned by this lab; nothing to do"
    if info.get("Type") != "Private":
        return False, f"it is a {info.get('Type')} switch, not the Private switch this lab creates"
    vms = info.get("Vms") or []
    if not vms:
        return False, "no lab VM is attached to it, so there is no evidence it is ours; delete or rename it yourself if it is stale"
    foreign = [v["Name"] for v in vms if not v.get("Owned")]
    if foreign:
        return False, "VMs that are not ours are attached to it: " + ", ".join(foreign)
    return True, "it is Private and every VM attached to it is ours (" + ", ".join(v["Name"] for v in vms) + ")"


def _switch_adoption_facts() -> dict | None:
    name = get_internal_switch()
    ownership.assert_switch_allowed(name)
    q = ownership.ps_switch_owned("$sw")
    vm_owned = ownership.ps_owned("$v")
    return run_ps_json(render("host/switch_adoption_facts", switch_name=name, vm_owned=vm_owned, switch_owned=q),
                       timeout=90)


def adopt_untagged_switch(assume_yes: bool = False, input_fn=input) -> bool:
    """Re-tag and re-record this lab's switch if (and only if) plan_switch_adoption says it is ours."""
    name = get_internal_switch()
    info = _switch_adoption_facts()
    if info and not isinstance(info.get("Vms"), list):
        info["Vms"] = [info["Vms"]] if info.get("Vms") else []
    ok, why = plan_switch_adoption(info)
    if not ok:
        print(f"\n  Switch {name}: not adopting - {why}.\n")
        return False
    print(f"\n  Switch {name} lost its ownership note (a host reboot does that), but {why}.")
    print("  Re-tagging it as this lab's switch and recording its GUID in state/manifest.json.")
    if not assume_yes and input_fn("  Type 'yes' to continue: ").strip().lower() != "yes":
        print("  Cancelled.\n")
        return False
    ownership.assert_switch_allowed(name)
    run_ps(f'Set-VMSwitch -Name "{name}" -Notes "{ownership.note("switch")}"', timeout=60)
    ownership.record("switch", name, type="Private", id=str(info["Id"]).lower())
    log.info(f"[DOCTOR] Re-adopted switch {name} ({info['Id']})")
    print("  Done.\n")
    return True


# ── Ghost VM records (registered in Hyper-V but their files are gone) ────────

def remove_ghost_records(assume_yes: bool = False, input_fn=input) -> list[str]:
    """
    Clear broken VM registrations whose names are in THIS lab's config.
    Only the registration is destroyed (DestroySystem); no disk is deleted.
    A VM is a ghost only if Get-VM cannot see it but the virtualization
    provider still lists it in the critical-health state (25).
    """
    facts = host_facts()
    visible = {v["Name"] for v in facts["vms"]}
    ghosts = [r["Name"] for r in facts["registered"]
              if r["Name"] in ownership.lab_vm_names() and r["Name"] not in visible and r.get("Health") == 25]
    if not ghosts:
        print("\n  No broken VM records for this lab.\n")
        return []
    print("\n  Broken VM records that will be cleared (registration only, no files deleted):")
    for g in ghosts:
        print(f"    - {g}")
    if not assume_yes and input_fn("  Type 'yes' to continue: ").strip().lower() != "yes":
        print("  Cancelled.\n")
        return []
    for g in ghosts:
        ownership.assert_vm_allowed(g)
        run_ps(render("host/remove_ghost_vm", vm_name=g), timeout=180)
        log.info(f"[DOCTOR] Cleared broken VM record {g}")
    print()
    return ghosts
