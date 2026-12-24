"""
core/labs.py - several independent labs on one Hyper-V host (a class: one lab per student).

A lab is one config file.  The default lab is ACME_Automation_Steps.json; every other lab is
labs/<lab>.json, made with `new-lab`.  A command works on one lab at a time:

    python main.py labs                    list the labs on this host, and anything they would clash on
    python main.py new-lab s01             make labs/s01.json: its own VM names, switch, domain, lab id
    python main.py --lab s01 build         build, verify, stop, destroy ... that lab only

What keeps the labs apart:
  * every Hyper-V object a lab creates carries ITS tag (hvlab:<lab_id>); the allowlist is the lab's own
    VM and switch names, so `destroy` on one lab cannot see, let alone remove, another's
  * its own Private switch: labs cannot reach each other, so they can reuse the same addresses
  * its own ownership manifest (state/<lab>/), build checkpoint (logs/<lab>/) and generated passwords
    (.secrets/<lab>.json); the default lab keeps state/ and logs/ where they always were
  * the golden-image folder, the ISOs and the lab folder are shared on purpose (one 15 GB image serves
    every lab; each VM has its own folder named after it), and the golden-image "in use" check looks at
    every lab's VMs before it lets an image be rebuilt or deleted

What would break the separation is two labs that share a name: the same lab id (the tag), a VM name (the
tool finds VMs by name) or a switch name.  `validate`, `preflight` and `build` refuse a lab that does.

Everything here reads and writes config files only; nothing in this module talks to Hyper-V.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from pathlib import Path

import config_loader as cl
from core import config_check
from core.config_check import Issue

PLACEHOLDER = "Acme"      # what the default config names things after; a new lab swaps it for its own name
_PLACEHOLDER_FORMS = re.compile("|".join(sorted({PLACEHOLDER, PLACEHOLDER.upper(), PLACEHOLDER.lower()})))


# ── What a lab is called, as far as other labs are concerned ─────────────────

@dataclass
class LabInfo:
    lab_id: str
    path: Path
    is_default: bool
    vm_names: list
    switch: str
    domain: str = ""
    ram_gb: int | None = None         # the router, domain controller and workstation, as the lab's own profile sizes them
    headroom_gb: int | None = None
    profile: str = ""
    recorded_vms: int = 0             # VMs this lab's manifest says it created
    error: str = ""


def rel(path) -> str:
    """The path as it is shown to people: relative to the project when it is inside it."""
    try:
        return Path(path).resolve().relative_to(cl.PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def identity(cfg: dict, path, is_default: bool = False) -> LabInfo:
    """Who a config says it is.  Pure: reads only `cfg`."""
    hv = cfg.get("hyperv") or {}
    return LabInfo(
        lab_id=str(hv.get("lab_id", "acme")),
        path=Path(path),
        is_default=is_default,
        vm_names=[str(v.get("name", "")) for v in cfg.get("virtual_machines") or [] if isinstance(v, dict)],
        switch=str(hv.get("internal_switch", "AcmeBusiness")),
        domain=str((cfg.get("environment") or {}).get("domain_name", "")),
    )


def config_paths() -> list[Path]:
    """The default config, then labs/*.json (a file whose name starts with '_' or '.' is a note, not a lab)."""
    paths = [cl.CONFIG_PATH]
    folder = cl.labs_dir()
    if folder.is_dir():
        paths += sorted(p for p in folder.glob("*.json") if p.is_file() and p.name[0] not in "_.")
    return paths


def read_identity(path) -> LabInfo:
    """The identity in the config file at `path`; an unreadable file comes back with `error` set."""
    path = Path(path)
    is_default = path == cl.CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("the file does not hold a JSON object")
        return identity(cfg, path, is_default)
    except (OSError, ValueError) as e:
        return LabInfo(lab_id=path.stem, path=path, is_default=is_default, vm_names=[], switch="", error=str(e))


def describe(path) -> LabInfo:
    """A lab's identity plus what it needs (RAM) and whether it is built (its manifest)."""
    info = read_identity(path)
    if info.error:
        return info
    try:
        from core import profiles, ownership
        with cl.using(info.path):
            rows = profiles.lab_rows()
            info.profile = cl.get_resource_profile_name()
            info.ram_gb = sum(r["ram_gb"] for r in rows)
            info.headroom_gb = cl.get_ram_headroom_gb()
            info.recorded_vms = sum(1 for k in ownership.entries() if k.startswith("vm:"))
    except (cl.ConfigError, KeyError, ValueError, OSError) as e:
        info.error = f"{type(e).__name__}: {e}"
    return info


# ── Clashes ──────────────────────────────────────────────────────────────────

def find_conflicts(me: LabInfo, others: list[LabInfo]) -> list[Issue]:
    """What `me` shares with the other labs that it must not.  Pure.  Names compare case-blind (Windows does)."""
    issues: list[Issue] = []
    my_vms = {n.casefold(): n for n in me.vm_names if n}
    for o in others:
        if o.path == me.path:
            continue
        where = rel(o.path)
        if o.error:
            issues.append(Issue("WARN", where, f"cannot be read as a lab config, so it was not compared: {o.error}"))
            continue
        if o.lab_id.casefold() == me.lab_id.casefold():
            issues.append(Issue("ERROR", "hyperv.lab_id",
                                f"lab id '{me.lab_id}' is also used by {where}; every lab on a host needs its own "
                                "(it tags that lab's Hyper-V objects, so a shared id would let one lab touch the other's)"))
        for n in o.vm_names:
            if n and n.casefold() in my_vms:
                issues.append(Issue("ERROR", "virtual_machines",
                                    f"VM name '{my_vms[n.casefold()]}' is also a VM of lab '{o.lab_id}' ({where}); "
                                    "the tool finds VMs by name, so two labs cannot share one"))
        if o.switch and me.switch and o.switch.casefold() == me.switch.casefold():
            issues.append(Issue("ERROR", "hyperv.internal_switch",
                                f"switch name '{me.switch}' is also the switch of lab '{o.lab_id}' ({where})"))
    return issues


def conflicts_for_active() -> list[Issue]:
    """The active lab against every other config on the host; plus: a labs/<x>.json must say lab_id <x>."""
    path = cl.active_config_path()
    me = identity(cl.load_config(), path, cl.is_default_config())
    issues = find_conflicts(me, [read_identity(p) for p in config_paths()])
    if path.parent == cl.labs_dir() and path.stem.casefold() != me.lab_id.casefold():
        issues.append(Issue("ERROR", "hyperv.lab_id",
                            f"{rel(path)} says lab_id '{me.lab_id}' but its file name is '{path.stem}'; they must match "
                            f"so that --lab {path.stem} finds the lab it names"))
    return issues


def issues_for_active() -> list[Issue]:
    """Everything wrong with the active lab's config: its own mistakes, then clashes with the other labs."""
    return config_check.validate(cl.load_config()) + conflicts_for_active()


# ── Making a lab ─────────────────────────────────────────────────────────────

def prefix_for(lab_id: str) -> str:
    """'s01' -> 'S01', 'lab-a' -> 'LabA': the start of every VM and switch name of the lab."""
    return "".join(part.capitalize() for part in lab_id.split("-") if part)


def netbios_for(lab_id: str) -> str:
    return lab_id.replace("-", "").upper()


def make_config(template: dict, lab_id: str) -> dict:
    """The template lab renamed to `lab_id`: VM names, switch, DHCP scope, home-directory paths, domain, NetBIOS name.
    Pure.  Keys that start with '_' are notes and are kept as written."""
    swap = {PLACEHOLDER: prefix_for(lab_id), PLACEHOLDER.upper(): netbios_for(lab_id), PLACEHOLDER.lower(): lab_id}

    def rename(value):
        if isinstance(value, str):
            return _PLACEHOLDER_FORMS.sub(lambda m: swap[m.group(0)], value)          # one pass: never re-reads its own output
        if isinstance(value, list):
            return [rename(v) for v in value]
        if isinstance(value, dict):
            return {k: (v if str(k).startswith("_") else rename(v)) for k, v in value.items()}
        return value

    cfg = rename(copy.deepcopy(template))
    cfg.setdefault("hyperv", {})["lab_id"] = lab_id
    return cfg


def new_lab(lab_id: str, dry_run: bool = False) -> int:
    """Write labs/<lab_id>.json from the default lab's config.  Refuses anything that would clash or overwrite."""
    lab_id = str(lab_id or "").strip().lower()
    if not cl.valid_lab_name(lab_id):
        raise cl.ConfigError(f"'{lab_id}' is not a usable lab name: 1-8 characters, lower-case letters, digits or '-', "
                             "starting with a letter (for example s01 or team-a).")
    target = cl.labs_dir() / f"{lab_id}.json"
    if target.exists():
        raise cl.ConfigError(f"{rel(target)} already exists; nothing was changed. Edit it, or pick another name.")

    with open(cl.CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = make_config(json.load(f), lab_id)

    errors = [i for i in config_check.validate(cfg) if i.level == "ERROR"]
    errors += [i for i in find_conflicts(identity(cfg, target), [read_identity(p) for p in config_paths()])
               if i.level == "ERROR"]
    if errors:
        shown = "\n".join(f"    {i.where}: {i.message}" for i in errors[:8])
        raise cl.ConfigError(f"a lab named '{lab_id}' would not be valid:\n{shown}")

    info = identity(cfg, target)
    print(f"  Lab '{lab_id}'  ->  {rel(target)}")
    print(f"    VMs      {', '.join(info.vm_names)}")
    print(f"    switch   {info.switch} (Private)")
    print(f"    domain   {info.domain}  (NetBIOS {(cfg.get('environment') or {}).get('netbios_name', '')})")
    print(f"    network  {((cfg.get('environment') or {}).get('network') or {}).get('subnet', '')}, the same as every lab: "
          "each lab's switch is Private, so labs cannot see each other")
    if dry_run:
        print("\n  Dry run: nothing was written.\n")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "x", encoding="utf-8") as f:                      # 'x': never overwrite
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print("\n  Written. Next:")
    for step in ("validate", "preflight", "build"):
        print(f"    python main.py --lab {lab_id} {step}")
    print()
    return 0


# ── Listing ──────────────────────────────────────────────────────────────────

def format_lab(info: LabInfo, active: bool) -> list[str]:
    mark = "*" if active else " "
    kind = "default" if info.is_default else rel(info.path)
    if info.error:
        return [f"  {mark} {info.lab_id:<9} ({kind})   UNREADABLE: {info.error}"]
    built = f"{info.recorded_vms} VM(s) recorded as built" if info.recorded_vms else "not built"
    ram = f"{info.ram_gb} GB RAM ({info.profile})" if info.ram_gb is not None else "RAM unknown"
    return [f"  {mark} {info.lab_id:<9} ({kind})",
            f"        VMs     {', '.join(info.vm_names)}",
            f"        switch  {info.switch}      domain  {info.domain}",
            f"        needs   {ram}      {built}"]


def show_labs() -> int:
    """`python main.py labs`: the labs on this host and what they would clash on.  Reads files only."""
    labs = [describe(p) for p in config_paths()]
    active = cl.active_config_path()
    print(f"\n  Labs on this host ({len(labs)}); * = the one this command works on (--lab NAME picks another)\n")
    for info in labs:
        for line in format_lab(info, info.path == active):
            print(line)
        print()

    sized = [i for i in labs if i.ram_gb is not None]
    if len(sized) > 1:
        vm_gb = sum(i.ram_gb for i in sized)
        head = max(i.headroom_gb or 0 for i in sized)
        print(f"  All {len(sized)} labs running together need {vm_gb} GB for their VMs + {head} GB kept for the host = {vm_gb + head} GB free.")
        print("  (Labs share the host's memory: start only as many as fit. `python main.py profiles` shows what is free now.)\n")

    errors = 0
    for n, a in enumerate(labs):
        for b in labs[n + 1:]:
            if a.error or b.error:
                continue                                               # already shown as UNREADABLE above
            for issue in find_conflicts(a, [b]):
                errors += issue.level == "ERROR"
                print(f"  {issue.level}: {rel(a.path)} and {rel(b.path)} - {issue.where}: {issue.message}")
    if errors:
        print("\n  These labs clash; a build of either will refuse until the names differ.\n")
    else:
        print("  No clashes between labs.\n")
    return 1 if errors else 0
