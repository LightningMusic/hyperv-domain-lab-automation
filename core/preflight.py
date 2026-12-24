"""
core/preflight.py - read-only checks that run BEFORE anything is created.

Nothing here changes the host.  Every check reports PASS / WARN / FAIL; any
FAIL aborts the build.  `python main.py preflight` runs the same checks on demand.
"""
from __future__ import annotations

import ipaddress
import os
import shutil
from dataclasses import dataclass

from config_loader import (
    PROJECT_ROOT, get_vms, get_lab_root, get_server_iso, get_win11_iso,
    get_internal_switch, get_uplink_switch_id, get_uplink_switch_name,
    get_network_config, get_preflight_config, is_within_project,
)
import config_loader as cl
from core import ownership
from utils.powershell_runner import run_ps_json
from utils.ps_scripts import render
from utils.logger import get_logger

log = get_logger("preflight")


class PreflightError(RuntimeError):
    pass


@dataclass
class Check:
    name: str
    status: str      # PASS | WARN | FAIL
    detail: str = ""


def _shown_path(path) -> str:
    """`path` relative to the project for display.  (os.path.relpath raises when they are on different drives.)"""
    try:
        return os.path.relpath(path, PROJECT_ROOT)
    except ValueError:
        return str(path)


def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def host_facts() -> dict:
    """
    One read-only query for everything the checks (and teardown) need.
    Privacy: the Notes of VMs/switches are NOT read back; only an 'Owned'
    yes/no computed on the host, so other labs' notes never enter our logs.
    """
    script = render("host/host_facts", owned=ownership.ps_owned(), switch_owned=ownership.ps_switch_owned())
    facts = run_ps_json(script, timeout=120) or {}
    for key in ("vms", "registered", "switches", "ips", "nats"):
        facts[key] = _as_list(facts.get(key))
    return facts


# ── Individual checks (pure functions of facts + config: unit-testable) ──────

def check_hyperv(facts) -> Check:
    if facts.get("vmms") == "Running":
        return Check("Hyper-V (vmms) running", "PASS")
    return Check("Hyper-V (vmms) running", "FAIL", f"vmms status is '{facts.get('vmms') or 'not installed'}'")


def check_media() -> list[Check]:
    out = []
    for label, iso in (("Server ISO", get_server_iso()), ("Windows 11 ISO", get_win11_iso())):
        if os.path.isfile(iso):
            out.append(Check(label, "PASS", _shown_path(iso)))
        else:
            out.append(Check(label, "FAIL", f"missing: {iso} (see install_media/README.md)"))
    return out


def check_disk(min_free_gb: int) -> Check:
    root = get_lab_root()
    if not is_within_project(root):
        return Check("Lab root inside project", "FAIL", root)
    free_gb = shutil.disk_usage(PROJECT_ROOT).free / 1024 ** 3
    if free_gb < min_free_gb:
        return Check("Free disk space", "FAIL", f"{free_gb:.0f} GB free, need {min_free_gb} GB")
    return Check("Free disk space", "PASS", f"{free_gb:.0f} GB free (need {min_free_gb} GB)")


def check_ram(facts, vm_names: list[str], headroom_gb: int) -> Check:
    """
    Is there room to start the named VMs?  A VM that is already running holds its memory, so it is no
    longer part of "free" RAM and is not counted again (this is what makes a resumed build pass).  A VM
    that exists is counted at the memory it is actually configured with, which differs from the config
    after a profile change until `resize` has been run; one that does not exist yet, at the config's size.
    """
    from core import profiles
    running = {v["Name"] for v in facts.get("vms", []) if v.get("State") == "Running"}
    need = sum(profiles.configured_gb(facts, v) for v in get_vms() if v["name"] in vm_names and v["name"] not in running)
    result = check_ram_need(facts, need, headroom_gb)
    if result.status == "FAIL":
        hint = profiles.ram_hint(facts, vm_names)
        if hint:
            result = Check(result.name, result.status, f"{result.detail}. {hint}")
    return result


def check_ram_need(facts, need_gb: float, headroom_gb: int, what: str = "lab") -> Check:
    """Is `need_gb` of RAM available while leaving `headroom_gb` for the host?"""
    free = float(facts.get("freeMemGB") or 0)
    if free - need_gb < headroom_gb:
        return Check("Free RAM", "FAIL", f"{free:.1f} GB free; {what} needs {need_gb:g} GB + {headroom_gb} GB headroom")
    return Check("Free RAM", "PASS", f"{free:.1f} GB free; still to start: {need_gb:g} GB")


def check_vm_sizes(facts, vm_names: list[str]) -> list[Check]:
    """VMs that already exist but are not sized the way the active resource profile asks (fix: `resize`).  A warning, never a failure."""
    from core import profiles
    rows = [r for r in profiles.lab_rows() if r["name"] in vm_names]
    diffs = profiles.size_differences(facts, rows)
    if not diffs:
        return []
    return [Check("VM memory matches the resource profile", "WARN",
                  "; ".join(diffs) + ". Stop the lab and run 'python main.py resize' to apply the profile.")]


def check_vm_specs() -> list[Check]:
    """Catch configs that cannot install (before spending an hour finding out)."""
    from core.config_check import MIN_RAM_GB, MIN_RAM_WHY
    out = []
    for v in get_vms():
        role, name = v.get("role"), v["name"]
        if role == "workstation":    # Windows 11 hard requirements
            bad = []
            if int(v.get("cpu", 1)) < 2:      bad.append("needs >= 2 vCPU")
            if int(v.get("ram_gb", 0)) < 4:   bad.append("needs >= 4 GB RAM")
            if int(v.get("disk_gb", 0)) < 64: bad.append("needs >= 64 GB disk")
            out.append(Check(f"{name} meets Windows 11 minimums", "FAIL" if bad else "PASS", "; ".join(bad)))
        elif role in ("router", "domain_controller", "storage"):
            bad = []
            if int(v.get("disk_gb", 0)) < 32:
                bad.append("needs >= 32 GB disk")
            if int(v.get("ram_gb", 0)) < MIN_RAM_GB[role]:
                bad.append(f"needs >= {MIN_RAM_GB[role]} GB RAM ({MIN_RAM_WHY[role]})")
            if bad:
                out.append(Check(f"{name} meets Server 2022 minimums", "FAIL", "; ".join(bad)))
    return out


def check_vm_collisions(facts, vm_names: list[str]) -> list[Check]:
    out = []
    present = {v["Name"]: v for v in facts["vms"]}
    for name in vm_names:
        if name in present:
            if present[name].get("Owned"):
                out.append(Check(f"VM {name}", "PASS", f"exists, owned by this lab ({present[name]['State']}); will be reused"))
            else:
                out.append(Check(f"VM {name}", "FAIL", "a VM with this name exists and is NOT owned by this lab; it will not be touched"))
        elif any(r["Name"] == name for r in facts["registered"]):
            out.append(Check(f"VM {name}", "FAIL", "a broken (ghost) VM record with this name is registered; run 'python main.py doctor'"))
        else:
            out.append(Check(f"VM {name}", "PASS", "free to create"))
    return out


def check_switches(facts) -> list[Check]:
    out = []
    name = get_internal_switch()
    sw = next((s for s in facts["switches"] if s["Name"] == name), None)
    if sw is None:
        out.append(Check(f"Switch {name}", "PASS", "free to create (Private)"))
    elif not sw.get("Owned"):
        out.append(Check(f"Switch {name}", "FAIL",
                         "exists and is NOT owned by this lab; it will not be touched. If this lab built it "
                         "(a host reboot clears switch notes), run 'python main.py doctor' to re-adopt it"))
    elif sw.get("Type") != "Private":
        out.append(Check(f"Switch {name}", "FAIL", f"exists as {sw.get('Type')}; must be Private (run 'destroy' first)"))
    else:
        out.append(Check(f"Switch {name}", "PASS", "exists, Private, owned by this lab"))

    uid = get_uplink_switch_id().lower()
    if any(s["Id"].lower() == uid for s in facts["switches"]):
        out.append(Check(f"Uplink switch ({get_uplink_switch_name()})", "PASS", "present (router NIC will attach here)"))
    else:
        out.append(Check(f"Uplink switch ({get_uplink_switch_name()})", "FAIL",
                         f"switch {uid} not found; the router would have no internet"))
    return out


def check_subnet_overlap(facts) -> Check:
    subnet = ipaddress.ip_network(get_network_config().get("subnet", "192.168.4.0/24"), strict=False)
    clashes = []
    for cidr in facts["ips"]:
        try:
            if ipaddress.ip_interface(cidr).ip in subnet:
                clashes.append(f"host address {cidr}")
        except ValueError:
            pass
    for cidr in facts["nats"]:
        try:
            if ipaddress.ip_network(cidr, strict=False).overlaps(subnet):
                clashes.append(f"NAT {cidr}")
        except ValueError:
            pass
    if clashes:
        return Check(f"Lab subnet {subnet} free on host", "FAIL", "; ".join(clashes))
    return Check(f"Lab subnet {subnet} free on host", "PASS")


def check_credentials(facts, vm_names: list[str]) -> Check:
    """Lab passwords: generated and stored, literal in the config (warn), or a lab that predates them (fail)."""
    from core import credentials
    explicit = cl.explicit_password_settings()
    have = credentials.exists()
    owned = [v["Name"] for v in facts.get("vms", []) if v["Name"] in vm_names and v.get("Owned")]
    if cl.generated_credential_keys() and not have and owned:
        return Check("Lab credentials", "FAIL",
                     f"{', '.join(owned)} already exist but no generated passwords are stored (the lab was built "
                     "with the old built-in password). Run 'python main.py destroy' and build again, or put the "
                     "password the lab was built with in the config.")
    if explicit:
        return Check("Lab credentials", "WARN",
                     "literal password(s) in the config (" + ", ".join(explicit) + "); they are public if the "
                     'config is committed. Use "@generate" for per-build passwords.')
    if have:
        return Check("Lab credentials", "PASS", f"generated, stored in {_shown_path(credentials.store_path())}")
    return Check("Lab credentials", "PASS", "will be generated at build (never stored in the config or git)")


def check_secrets_ignored() -> Check:
    """The credentials folder must be covered by .gitignore, or a stray `git add .` publishes it."""
    gitignore = PROJECT_ROOT / ".gitignore"
    folder = str(cl.get_paths().get("secrets_dir", ".secrets")).strip("/\\")
    if not (PROJECT_ROOT / ".git").exists():
        return Check("Credentials folder is gitignored", "PASS", "not a git checkout")
    lines = [ln.strip().strip("/") for ln in gitignore.read_text(encoding="utf-8").splitlines()] if gitignore.exists() else []
    if folder in lines:
        return Check("Credentials folder is gitignored", "PASS", f"{folder}/ is listed in .gitignore")
    return Check("Credentials folder is gitignored", "FAIL", f"add '{folder}/' to .gitignore before building")


def check_media_age(max_days: int = 365, now: float | None = None) -> list[Check]:
    """Evaluation images go stale; an old one can install already expired. Warn, never fail."""
    import time
    now = time.time() if now is None else now
    out = []
    for label, iso in (("Server ISO", get_server_iso()), ("Windows 11 ISO", get_win11_iso())):
        if os.path.isfile(iso):
            age = int((now - os.path.getmtime(iso)) // 86400)
            if age > max_days:
                out.append(Check(f"{label} age", "WARN",
                                 f"the file is {age} days old; an old evaluation image can come up already expired "
                                 "(the VM then powers off hourly). A current download is safer."))
    return out


def check_config() -> Check:
    """The config file itself: consistent addresses, OU order, names that exist (core/config_check.py)."""
    from core import labs
    issues = labs.issues_for_active()                 # the config's own mistakes, then clashes with other labs on this host
    errors = [i for i in issues if i.level == "ERROR"]
    warns = [i for i in issues if i.level == "WARN"]
    if errors:
        shown = "; ".join(f"{i.where}: {i.message}" for i in errors[:3])
        more = f" (+{len(errors) - 3} more; run 'python main.py validate')" if len(errors) > 3 else ""
        return Check("Configuration", "FAIL", shown + more)
    if warns:
        return Check("Configuration", "WARN", "; ".join(f"{i.where}: {i.message}" for i in warns[:2]))
    return Check("Configuration", "PASS", "consistent")


def check_golden(vm_names: list[str]) -> list[Check]:
    """Golden images (core/golden.py): nothing to report while they are off."""
    from core import golden
    if not golden.enabled():
        return []
    out = []
    for key in golden.keys_for(vm_names):
        st = golden.status(key)
        name = f"Golden image '{key}'"
        if st["state"] == "missing":
            out.append(Check(name, "PASS", "not built yet; the build creates it first (one time, a full Windows install)"))
        elif not st["usable"]:
            out.append(Check(name, "FAIL", "; ".join(st["reasons"]) + f". Run: python main.py golden build {key} --force"))
        elif st["state"] == "stale":
            out.append(Check(name, "WARN", "usable, but " + "; ".join(st["reasons"])))
        else:
            out.append(Check(name, "PASS", f"ready ({(st['meta'].get('built') or '')[:10]}, {st['used_gb']:.1f} GB)"))
    return out


# ── Runner ───────────────────────────────────────────────────────────────────

def run_checks(facts: dict | None = None, vm_names: list[str] | None = None,
               ram_headroom_gb: int | None = None) -> list[Check]:
    from core.hyperv_manager import CORE_VMS
    facts = facts if facts is not None else host_facts()
    vm_names = list(vm_names or CORE_VMS)
    cfg = get_preflight_config()
    headroom = cfg["ram_headroom_gb"] if ram_headroom_gb is None else ram_headroom_gb
    checks = [check_config(), check_hyperv(facts)]
    checks += check_media()
    checks += check_media_age()
    checks += [check_disk(cfg["min_free_gb"]), check_ram(facts, vm_names, headroom)]
    checks += [check_credentials(facts, vm_names), check_secrets_ignored()]
    checks += check_vm_specs()
    checks += check_vm_sizes(facts, vm_names)
    checks += check_golden(vm_names)
    checks += check_vm_collisions(facts, vm_names)
    checks += check_switches(facts)
    checks.append(check_subnet_overlap(facts))
    return checks


def print_report(checks: list[Check]) -> None:
    icon = {"PASS": "PASS", "WARN": "WARN", "FAIL": "FAIL"}
    print()
    for c in checks:
        print(f"  [{icon[c.status]}] {c.name}" + (f"  -  {c.detail}" if c.detail else ""))
    fails = sum(c.status == "FAIL" for c in checks)
    warns = sum(c.status == "WARN" for c in checks)
    print(f"\n  {len(checks)} checks: {len(checks) - fails - warns} passed, {warns} warnings, {fails} failed\n")


def run_preflight(raise_on_fail: bool = True, vm_names: list[str] | None = None,
                  ram_headroom_gb: int | None = None) -> list[Check]:
    checks = run_checks(vm_names=vm_names, ram_headroom_gb=ram_headroom_gb)
    print_report(checks)
    if raise_on_fail and any(c.status == "FAIL" for c in checks):
        raise PreflightError("Preflight failed; nothing was changed. Fix the FAIL items above and retry.")
    return checks
