"""
core/lifecycle.py - day-to-day operation of a built lab: start, stop, snapshots.

    start             router -> domain controller -> workstation, each waited for until it answers
    stop              the reverse order, a graceful guest shutdown (--force powers off)
    snapshot NAME     one checkpoint per lab VM, all taken in the same power state
    snapshots         list the snapshot sets and whether each is complete
    restore NAME      roll every lab VM back to that set (discards what happened since)
    snapshot-delete NAME

Every rule that decides WHAT to touch is a pure function of host facts, so it is unit-tested
without Hyper-V.  Safety is the same as everywhere else in this tool: only VMs this lab owns,
and only checkpoints whose name carries this lab's tag ("hvlab:acme:NAME"); anything else on
the host is never started, stopped, restored or deleted.

`start` was run live against the real lab on 2026-12-24.  It found that "the guest answers
PowerShell" is not "the lab is up": a workstation that boots before the DC's DHCP server is
serving keeps a 169.254.x.x address.  So `start` waits for each VM's ROLE (router: NAT service;
DC: AD DS, DNS, DHCP, ADWS, Netlogon, KDC; workstation: a real lease, renewed if it has none).
"""
from __future__ import annotations

import re
import time

from core import ownership
from core.hyperv_manager import CORE_VMS, start_vm, is_windows_installed, exec_in_vm
from core.preflight import host_facts, check_ram
from config_loader import get_preflight_config
from utils.logger import get_logger
from utils.powershell_runner import run_ps, ps_array, ps_quote
from utils.ps_scripts import render

log = get_logger("lifecycle")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
STABLE_STATES = ("Running", "Off")


class LifecycleError(RuntimeError):
    """A lifecycle request that this tool refuses (bad name, wrong state, not ours ...)."""


# ── Names ────────────────────────────────────────────────────────────────────

def check_name(name) -> str:
    """Snapshot names are short and boring on purpose: they end up inside PowerShell and Hyper-V names."""
    if not name or not NAME_RE.match(str(name)):
        raise LifecycleError("give the snapshot a name of letters, digits, '.', '_' or '-' (at most 40 characters), "
                             "e.g. 'baseline'")
    return str(name)


def prefix() -> str:
    return f"{ownership.tag()}:"


def label(name: str) -> str:
    """The Hyper-V checkpoint name: 'hvlab:acme:baseline'."""
    return prefix() + check_name(name)


def start_order() -> list:
    return list(CORE_VMS)                       # router, domain controller, workstation


def stop_order() -> list:
    return list(reversed(CORE_VMS))


# ── Pure planning ────────────────────────────────────────────────────────────

def _vms(facts: dict) -> dict:
    return {v["Name"]: v for v in facts.get("vms", [])}


def lab_problems(facts: dict, names=None) -> list:
    """Reasons the lab cannot be operated on as a whole (a VM missing, or one that is not ours)."""
    present, out = _vms(facts), []
    for n in (names or start_order()):
        if n not in present:
            out.append(f"{n} does not exist (run 'python main.py build')")
        elif not present[n].get("Owned"):
            out.append(f"{n} exists but is not owned by this lab; refusing to touch it")
    return out


def plan_start(facts: dict) -> dict:
    present = _vms(facts)
    problems = lab_problems(facts)
    todo = [n for n in start_order() if n in present and present[n].get("Owned") and present[n].get("State") != "Running"]
    return {"start": todo, "problems": problems}


def plan_stop(facts: dict) -> dict:
    present = _vms(facts)
    problems = lab_problems(facts)
    todo = [n for n in stop_order() if n in present and present[n].get("Owned") and present[n].get("State") == "Running"]
    return {"stop": todo, "problems": problems}


def parse_snapshot_rows(text: str) -> list:
    """`snap|vm|name|created` lines -> [(vm, name, created)]."""
    rows = []
    for line in (text or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 4 and parts[0] == "snap":
            rows.append((parts[1], parts[2], "|".join(parts[3:])))
    return rows


def snapshot_sets(rows: list, names=None) -> dict:
    """
    Group OUR checkpoints into sets: {name: {"vms": {vm: created}, "complete": bool, "created": earliest}}.
    A checkpoint that does not start with this lab's tag (or sits on a VM that is not a lab VM)
    is not ours and does not appear here, so nothing downstream can ever act on it.
    """
    lab = set(names or start_order())
    sets: dict = {}
    for vm, snap, created in rows:
        if vm in lab and snap.startswith(prefix()):
            short = snap[len(prefix()):]
            sets.setdefault(short, {"vms": {}})["vms"][vm] = created
    for entry in sets.values():
        entry["complete"] = set(entry["vms"]) == lab
        entry["created"] = min(entry["vms"].values())
    return sets


def plan_snapshot(facts: dict, sets: dict, name: str) -> list:
    """Problems that stop a snapshot set from being taken ([] = go ahead)."""
    check_name(name)
    problems = lab_problems(facts)
    if problems:
        return problems
    present = _vms(facts)
    states = {present[n].get("State") for n in start_order()}
    odd = sorted(s for s in states if s not in STABLE_STATES)
    if odd:
        return [f"a lab VM is {', '.join(odd)}; start or stop the lab first"]
    if len(states) > 1:
        return ["the lab VMs are in different power states (some running, some off); start them all or stop them all "
                "first so the snapshot set is consistent"]
    if name in sets:
        return [f"a snapshot called '{name}' already exists; pick another name or run 'snapshot-delete {name}'"]
    return []


def plan_restore(sets: dict, name: str) -> list:
    check_name(name)
    if name not in sets:
        return [f"there is no snapshot called '{name}' (see 'python main.py snapshots')"]
    if not sets[name]["complete"]:
        missing = sorted(set(start_order()) - set(sets[name]["vms"]))
        return [f"snapshot '{name}' is incomplete (missing on {', '.join(missing)}); restoring part of a lab "
                "would leave it inconsistent"]
    return []


# ── Reading the host ─────────────────────────────────────────────────────────

def read_snapshots() -> dict:
    out = run_ps(render("host/snapshot_list", vm_names=ps_array(start_order())), return_output=True, quiet=True, timeout=120)
    return snapshot_sets(parse_snapshot_rows(out))


# ── start / stop ─────────────────────────────────────────────────────────────

READY_PROBES = {"router": "probes/ready_router", "domain_controller": "probes/ready_dc",
                "workstation": "probes/ready_workstation"}


def parse_ready(output: str) -> tuple[bool, str]:
    """`ready=True|False` and `detail=...` lines from a readiness probe.  Pure."""
    kv = {}
    for line in (output or "").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep:
            kv[key] = value.strip()
    return kv.get("ready", "").lower() == "true", kv.get("detail", "")


def guest_ready(name: str) -> tuple[bool, str]:
    """Is the guest's ROLE up, not merely Windows?  (A workstation that boots before the DC's DHCP
    server is serving comes up with a 169.254.x.x address and no domain; that is not 'ready'.)"""
    role = _role_of(name)
    if role not in READY_PROBES:
        return True, "no readiness probe for this role"
    return parse_ready(exec_in_vm(name, render(READY_PROBES[role]), return_output=True, timeout=90, quiet=True))


def _repair(name: str) -> None:
    """Nudge a VM that is up but not yet useful.  Each repair is safe to repeat; it raises while it has not worked yet."""
    role = _role_of(name)
    if role == "workstation":
        exec_in_vm(name, render("guest/dhcp_renew"), timeout=90, quiet=True)          # no lease yet: ask again now
    elif role == "domain_controller":
        exec_in_vm(name, render("guest/dhcp_restart"), timeout=150, quiet=True)       # DHCP gave up before AD DS was up


def _wait_ready(name: str, timeout_minutes: int, sleep=None, now=None, probe=None, repair=None) -> tuple[bool | None, str]:
    """
    Wait until the guest answers over PowerShell Direct AND its role is up (see guest_ready).
    Returns (state, detail): True = ready, False = timed out (detail says what was missing),
    None = cannot tell (no stored credentials).  A VM that is up but stuck is nudged about once
    a minute (see _repair): a workstation without a lease asks again (Windows retries only every
    few minutes), and a DHCP server that gave up before Active Directory was ready is restarted.
    """
    from core import credentials
    from config_loader import get_admin_password
    sleep, now = sleep or time.sleep, now or time.time
    probe, repair = probe or guest_ready, repair or _repair
    try:
        get_admin_password()                  # is_windows_installed() hides errors, so check this up front
    except credentials.CredentialsError:
        return None, ""
    deadline = now() + timeout_minutes * 60
    last, last_repair = "the guest is not answering yet", -1e9
    while now() < deadline:
        if is_windows_installed(name):
            try:
                ok, detail = probe(name)
            except Exception as e:                                   # the guest may still be settling
                ok, detail = False, "readiness check failed: " + ((str(e).strip().splitlines() or [''])[-1][:120])
            if ok:
                return True, detail
            last = detail
            # Only a "stopped servicing" DHCP server needs a restart; a service that is merely still starting just needs time.
            stuck = _role_of(name) == "workstation" or "stopped servicing" in detail
            if stuck and now() - last_repair >= 60:
                last_repair = now()
                try:
                    repair(name)
                except Exception:
                    pass                                              # not fixed yet; the next probe tells
        sleep(15)
    return False, last


def _role_of(name: str):
    from config_loader import get_vms
    return next((v.get("role") for v in get_vms() if v["name"] == name), None)


def start_lab(wait: bool = True, ram_headroom_gb: int | None = None, dry_run: bool = False,
              timeout_minutes: int = 10, facts: dict | None = None) -> int:
    facts = facts if facts is not None else host_facts()
    plan = plan_start(facts)
    if plan["problems"]:
        for p in plan["problems"]:
            print(f"  ! {p}")
        return 1
    if not plan["start"]:
        print("\n  The lab is already running.\n")
        return 0
    headroom = get_preflight_config()["ram_headroom_gb"] if ram_headroom_gb is None else ram_headroom_gb
    ram = check_ram(facts, plan["start"], headroom)
    print(f"\n  Start order: {' -> '.join(plan['start'])}")
    if ram.status == "FAIL":
        print(f"  ! Not enough free RAM to start the lab: {ram.detail}\n    Close other programs or lower --ram-headroom-gb.\n")
        return 1
    if dry_run:
        print("  Dry run: nothing was started.\n")
        return 0
    all_ready = True
    for name in plan["start"]:
        start_vm(name, first_boot=False)             # never presses the boot key: installed VMs have no media
        if wait:
            ready, detail = _wait_ready(name, timeout_minutes)
            if ready is False:
                all_ready = False
            print(f"  {name}: " + {True: f"up and ready ({detail})" if detail else "up and ready",
                                   False: f"started, but NOT ready after {timeout_minutes} min: {detail}",
                                   None: "started (no stored credentials, so not waiting for the guest)"}[ready])
        else:
            print(f"  {name}: started")
    print()
    return 0 if all_ready else 1


def stop_lab(force: bool = False, dry_run: bool = False, timeout_minutes: int = 5, facts: dict | None = None) -> int:
    facts = facts if facts is not None else host_facts()
    plan = plan_stop(facts)
    if plan["problems"]:
        for p in plan["problems"]:
            print(f"  ! {p}")
        return 1
    if not plan["stop"]:
        print("\n  The lab is already stopped.\n")
        return 0
    print(f"\n  Stop order: {' -> '.join(plan['stop'])}  ({'power off' if force else 'graceful guest shutdown'})")
    if dry_run:
        print("  Dry run: nothing was stopped.\n")
        return 0
    for name in plan["stop"]:
        ownership.assert_vm_allowed(name)
        command = f"Stop-VM -Name {ps_quote(name)} -TurnOff -Force" if force else f"Stop-VM -Name {ps_quote(name)} -Confirm:$false"
        try:
            run_ps(command, timeout=timeout_minutes * 60)
        except RuntimeError as e:
            print(f"  ! {name} did not stop cleanly: {(str(e).strip().splitlines() or [''])[0][:160]}\n"
                  f"    Try 'python main.py stop --force' (like pulling the plug).")
            return 1
        print(f"  {name}: stopped")
    print()
    return 0


# ── snapshots ────────────────────────────────────────────────────────────────

def take_snapshot(name: str, dry_run: bool = False, facts: dict | None = None, sets: dict | None = None) -> int:
    check_name(name)
    facts = facts if facts is not None else host_facts()
    sets = sets if sets is not None else read_snapshots()
    problems = plan_snapshot(facts, sets, name)
    if problems:
        for p in problems:
            print(f"  ! {p}")
        return 1
    state = _vms(facts)[start_order()[0]].get("State")
    print(f"\n  Snapshot '{name}' of {', '.join(start_order())} (all {state})")
    if dry_run:
        print("  Dry run: no snapshot was taken.\n")
        return 0
    for vm in start_order():
        ownership.assert_vm_allowed(vm)
        run_ps(render("host/snapshot_create", vm_name=ps_quote(vm), snapshot_name=ps_quote(label(name))), timeout=600)
        print(f"  {vm}: done")
    print()
    return 0


def show_snapshots(sets: dict | None = None) -> int:
    sets = sets if sets is not None else read_snapshots()
    if not sets:
        print("\n  No snapshots of this lab yet. Take one with:  python main.py snapshot baseline\n")
        return 0
    print()
    for name in sorted(sets, key=lambda n: sets[n]["created"]):
        s = sets[name]
        status = "complete" if s["complete"] else "INCOMPLETE (on " + ", ".join(sorted(s["vms"])) + ")"
        print(f"  {name:<24} {len(s['vms'])}/{len(start_order())} VMs  {status}  {s['created'][:19].replace('T', ' ')}")
    print()
    return 0


def restore_snapshot(name: str, assume_yes: bool = False, dry_run: bool = False, input_fn=input,
                     facts: dict | None = None, sets: dict | None = None) -> int:
    check_name(name)
    facts = facts if facts is not None else host_facts()
    sets = sets if sets is not None else read_snapshots()
    problems = lab_problems(facts) + plan_restore(sets, name)
    if problems:
        for p in problems:
            print(f"  ! {p}")
        return 1
    running = plan_stop(facts)["stop"]
    print(f"\n  Restore '{name}': every lab VM goes back to how it was then; everything done since is LOST.")
    if running:
        print(f"  Running VMs are powered off first: {', '.join(running)}")
    if dry_run:
        print("  Dry run: nothing was changed.\n")
        return 0
    if not assume_yes and input_fn(f"  Type '{name}' to confirm: ").strip() != name:
        print("  Cancelled. Nothing was changed.\n")
        return 1
    for vm in running:
        ownership.assert_vm_allowed(vm)
        run_ps(f"Stop-VM -Name {ps_quote(vm)} -TurnOff -Force", timeout=300)
    for vm in start_order():
        ownership.assert_vm_allowed(vm)
        run_ps(render("host/snapshot_restore", vm_name=ps_quote(vm), snapshot_name=ps_quote(label(name))), timeout=600)
        print(f"  {vm}: restored")
    print("\n  Done. Start the lab with:  python main.py start\n")
    return 0


def delete_snapshot(name: str, assume_yes: bool = False, dry_run: bool = False, input_fn=input,
                    sets: dict | None = None) -> int:
    check_name(name)
    sets = sets if sets is not None else read_snapshots()
    if name not in sets:
        print(f"  ! there is no snapshot called '{name}' (see 'python main.py snapshots')")
        return 1
    vms = [v for v in start_order() if v in sets[name]["vms"]]
    print(f"\n  Delete snapshot '{name}' from {', '.join(vms)}.")
    if dry_run:
        print("  Dry run: nothing was deleted.\n")
        return 0
    if not assume_yes and input_fn(f"  Type '{name}' to confirm: ").strip() != name:
        print("  Cancelled. Nothing was changed.\n")
        return 1
    for vm in vms:
        ownership.assert_vm_allowed(vm)
        run_ps(render("host/snapshot_delete", vm_name=ps_quote(vm), snapshot_name=ps_quote(label(name))), timeout=900)
        print(f"  {vm}: deleted")
    print()
    return 0
