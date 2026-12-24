"""
core/profiles.py - resource profiles: the same lab at a different memory size.

The standard lab needs about 18 GB of FREE RAM (10 GB for the VMs plus 8 GB kept for the host).  A
classroom laptop, or a PC with a browser and an editor open, often has 7-16 GB.  A profile is a named
set of VM memory sizes (per role) and a host reserve, defined in the config ("resource_profiles"):

    python main.py profiles                  what each profile needs, and which ones fit right now
    python main.py build --profile small     create the VMs at that size
    python main.py resize --profile small    shrink (or grow) a lab that is already built: memory only,
                                             and only while its VMs are Off (nothing is rebuilt)
    python main.py start --profile small     same checks against that profile

Everything that decides what fits is a pure function of the config and the host facts, tested offline.
`resize` is the only part that changes Hyper-V: Set-VMMemory on VMs this lab owns, while they are Off.
Windows 11's own minimum (4 GB) and Windows Server's (2 GB with a desktop) are not negotiable: the
config check refuses a profile below them.
"""
from __future__ import annotations

import config_loader as cl
from core import ownership
from utils.logger import get_logger
from utils.powershell_runner import run_ps, ps_quote
from utils.ps_scripts import render

log = get_logger("profiles")

ROLES = ("router", "domain_controller", "workstation")       # the VMs start, stop, snapshot and verify operate on
LABEL = {"router": "router", "domain_controller": "domain controller", "workstation": "workstation"}
_EPSILON = 0.01


# ── What a profile means ─────────────────────────────────────────────────────

def lab_rows(profile_name: str | None = None) -> list[dict]:
    """[{name, role, ram_gb}] for the router, domain controller and workstation as `profile_name` (default: the active one) sizes them."""
    vms = cl.apply_profile(cl.get_base_vms(), cl.get_resource_profile(profile_name))
    rows = []
    for role in ROLES:
        vm = next((v for v in vms if v.get("role") == role), None)
        if vm:
            rows.append({"name": vm["name"], "role": role, "ram_gb": int(vm.get("ram_gb", 2))})
    return rows


def summarize(name: str) -> dict:
    rows = lab_rows(name)
    vm_gb = sum(r["ram_gb"] for r in rows)
    headroom = cl.get_ram_headroom_gb(name)
    return {"name": name, "description": cl.get_resource_profile(name)["description"],
            "active": name == cl.get_resource_profile_name(),
            "rows": rows, "vm_gb": vm_gb, "headroom_gb": headroom, "need_gb": vm_gb + headroom}


def summaries() -> list[dict]:
    """Every profile, the most comfortable (largest) first."""
    return sorted((summarize(n) for n in cl.get_resource_profiles()), key=lambda s: -s["need_gb"])


def fits(summary: dict, free_gb) -> bool:
    return free_gb is not None and float(free_gb) >= summary["need_gb"]


def recommend(items: list[dict], free_gb) -> str | None:
    """The most comfortable profile that fits `free_gb` of free RAM, or None."""
    ok = [s for s in items if fits(s, free_gb)]
    return max(ok, key=lambda s: s["need_gb"])["name"] if ok else None


def format_summary(s: dict, free_gb) -> list[str]:
    parts = " + ".join(f"{r['ram_gb']} GB {LABEL[r['role']]}" for r in s["rows"])
    if free_gb is None:
        verdict = ""
    elif fits(s, free_gb):
        verdict = "   <- fits now"
    else:
        verdict = f"   (short by {s['need_gb'] - float(free_gb):.1f} GB now)"
    lines = [f"  {'*' if s['active'] else ' '} {s['name']:<10} needs {s['need_gb']:>2} GB free:  {parts} = {s['vm_gb']} GB, "
             f"+ {s['headroom_gb']} GB for the host{verdict}"]
    if s["description"]:
        lines.append(f"      {s['description']}")
    return lines


# ── Existing VMs against a profile (pure) ────────────────────────────────────

def _vm_facts(facts: dict) -> dict:
    return {v["Name"]: v for v in facts.get("vms", [])}


def sized_for(vm: dict, gb: float) -> bool:
    """Is this VM (a host_facts entry) configured as Dynamic Memory with startup AND cap at `gb`?  Unknown counts as no."""
    start, cap = vm.get("StartupGB"), vm.get("MaxGB")
    if start is None or cap is None or not vm.get("DynamicMemory"):
        return False
    return abs(float(start) - gb) < _EPSILON and abs(float(cap) - gb) < _EPSILON


def configured_gb(facts: dict, vm: dict) -> float:
    """What starting this VM takes from the host: the memory it is actually configured with, else the config's figure."""
    have = _vm_facts(facts).get(vm["name"])
    actual = have.get("StartupGB") if have else None
    return float(actual) if actual else float(vm.get("ram_gb", 2))


def size_differences(facts: dict, rows: list[dict]) -> list[str]:
    """How the lab's existing VMs differ from `rows` (lab_rows of a profile).  A VM that does not exist yet is not a difference."""
    have, out = _vm_facts(facts), []
    for r in rows:
        vm = have.get(r["name"])
        if vm is None or sized_for(vm, r["ram_gb"]):
            continue
        start, cap = vm.get("StartupGB"), vm.get("MaxGB")
        if start is not None and abs(float(start) - r["ram_gb"]) >= _EPSILON:
            out.append(f"{r['name']} has {float(start):g} GB, the profile wants {r['ram_gb']} GB")
        elif cap is not None and abs(float(cap) - r["ram_gb"]) >= _EPSILON:
            out.append(f"{r['name']} has no {r['ram_gb']} GB memory cap (it may grow to {float(cap):g} GB)")
        else:
            out.append(f"{r['name']}'s memory settings could not be read")
    return out


def ram_hint(facts: dict, vm_names) -> str:
    """For a failed RAM check: what would help, in plain words.  '' when there is nothing useful to add."""
    active = cl.get_resource_profile_name()
    sentences, have = [], _vm_facts(facts)
    bigger = [f"{r['name']} has {float(have[r['name']]['StartupGB']):g} GB, the profile wants {r['ram_gb']} GB"
              for r in lab_rows()
              if r["name"] in set(vm_names) and r["name"] in have
              and float(have[r["name"]].get("StartupGB") or 0) > r["ram_gb"] + _EPSILON]
    if bigger:
        sentences.append(f"These VMs are larger than the '{active}' profile: {'; '.join(bigger)}. "
                         "Stop the lab and run 'python main.py resize' to apply it.")
    best = recommend(summaries(), float(facts.get("freeMemGB") or 0))
    if best and best != active:
        sentences.append(f"The '{best}' profile would fit this much free RAM: 'python main.py build --profile {best}' "
                         f"for a new lab, or 'python main.py resize --profile {best}' for one that is built and stopped.")
    return " ".join(sentences)


# ── resize ───────────────────────────────────────────────────────────────────

def plan_resize(facts: dict, rows: list[dict]) -> dict:
    """What `resize` would do: {'changes': [(name, from_gb, to_gb)], 'problems': [...]}.  Pure.  Any problem means NOTHING is changed."""
    have = _vm_facts(facts)
    changes, problems = [], []
    for r in rows:
        name, vm = r["name"], have.get(r["name"])
        if vm is None:
            problems.append(f"{name} does not exist (run 'python main.py build')")
        elif not vm.get("Owned"):
            problems.append(f"{name} exists but is not owned by this lab; refusing to touch it")
        elif sized_for(vm, r["ram_gb"]):
            continue                                              # already right, whatever its power state
        elif vm.get("State") != "Off":
            problems.append(f"{name} is {vm.get('State')}; its memory can only be changed while it is Off "
                            "(run 'python main.py stop')")
        else:
            changes.append((name, vm.get("StartupGB"), r["ram_gb"]))
    return {"changes": changes, "problems": problems}


def resize_lab(dry_run: bool = False, facts: dict | None = None, sets: dict | None = None) -> int:
    """Apply the active profile's memory sizes to the lab's existing VMs.  Memory only; the VMs must be Off."""
    from core import lifecycle
    from core.preflight import host_facts
    profile = cl.get_resource_profile_name()
    rows = lab_rows(profile)
    facts = facts if facts is not None else host_facts()
    plan = plan_resize(facts, rows)
    if plan["problems"]:
        for p in plan["problems"]:
            print(f"  ! {p}")
        print("  Nothing was changed.\n")
        return 1
    if not plan["changes"]:
        print(f"\n  Every lab VM already has the memory the '{profile}' profile asks for.\n")
        return 0
    print(f"\n  Resize the lab to the '{profile}' profile (memory only; disks and settings are not touched)")
    for name, old, new in plan["changes"]:
        print(f"  {name}: {'?' if old is None else format(float(old), 'g')} GB -> {new} GB")
    if dry_run:
        print("  Dry run: nothing was changed.\n")
        return 0
    for name, _, new in plan["changes"]:
        ownership.assert_vm_allowed(name)
        run_ps(render("host/resize_vm_memory", vm_name=ps_quote(name), ram=f"{new * 1024}MB"), timeout=120)
        print(f"  {name}: resized")
    sets = sets if sets is not None else lifecycle.read_snapshots()
    if sets:
        print(f"\n  Note: the snapshot set(s) {', '.join(sorted(sets))} remember the OLD memory sizes; restoring one "
              "brings them back.\n  Take a new one after this ('python main.py snapshot NAME').")
    print()
    return 0


# ── profiles (read-only) ─────────────────────────────────────────────────────

def show_profiles(facts: dict | None = None) -> int:
    free = None
    try:
        from core.preflight import host_facts
        facts = facts if facts is not None else host_facts()
        free = float(facts["freeMemGB"]) if facts.get("freeMemGB") is not None else None
    except Exception as e:                                       # a profile table is still useful without the host
        log.warning(f"could not read the host's free RAM: {e}")
        facts = None
    items = summaries()
    print(f"\n  Resource profiles (* = in use: '{cl.get_resource_profile_name()}')\n")
    for s in items:
        for line in format_summary(s, free):
            print(line)
    if free is not None:
        best = recommend(items, free)
        print(f"\n  Free RAM now: {free:.1f} GB. " +
              (f"The most comfortable profile that fits is '{best}'." if best else
               "No profile fits right now: close something, or lower ram_headroom_gb."))
    if facts:
        diffs = size_differences(facts, lab_rows())
        if diffs:
            print(f"\n  The lab that is built differs from the '{cl.get_resource_profile_name()}' profile: " + "; ".join(diffs) +
                  ".\n  Apply it (the VMs must be stopped) with:  python main.py resize")
    print("\n  Use one:  python main.py build --profile NAME      (a new lab)"
          "\n            python main.py resize --profile NAME     (a lab that is built and stopped)\n")
    return 0
