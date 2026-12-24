"""
core/golden.py - golden images: install Windows ONCE, capture it, build lab VMs on top of it.

Installing Windows takes 10-25 minutes per VM, every build.  A golden image pays that cost once:
a work VM is installed from the evaluation ISO, Sysprep generalizes it (removes the machine
identity), and its disk is kept read-only in golden/.  Every lab VM is then a DIFFERENCING disk
over that file: it is created in seconds, first-boots through Windows' short "specialize" step
with its own name and its own freshly generated administrator password, and stores only what it
changes.  `destroy` + `build` becomes minutes instead of an hour, and a class of several labs
shares one copy of Windows.

There are three images, one per install profile the lab uses:

    server-core     Windows Server 2022 Core                  (router)
    server-desktop  Windows Server 2022 Desktop Experience    (domain controller, storage)
    client          Windows 11 Enterprise evaluation          (workstation)

Safety:
  * The work VMs have reserved names (<Lab>GoldCore ...), are tagged like every other VM this
    tool makes, and are NOT connected to any network, not even the lab switch.
  * A golden image is built with a throwaway password that exists only in this process (never
    stored, never reused); a VM built on the image overwrites the account password on first boot.
  * An image is never deleted or rebuilt while a VM is built on it.
  * Everything lives under the project folder, and golden/ is gitignored (it holds Windows).

Turn it on with  "golden_images": {"enabled": true}  in the config.  `python main.py golden ...`
builds, checks and removes images; with it enabled, `build` builds any missing image first.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

import config_loader as cl
from core import credentials, ownership
from utils.powershell_runner import run_ps, run_ps_json
from utils.ps_scripts import render
from utils.logger import get_logger

log = get_logger("golden")


class GoldenError(RuntimeError):
    """A golden image is missing, unusable, or cannot be built."""


KEYS = ("server-core", "server-desktop", "client")

TITLES = {
    "server-core":    "Windows Server 2022 Core",
    "server-desktop": "Windows Server 2022 Desktop Experience",
    "client":         "Windows 11 Enterprise (evaluation)",
}

# Which image a VM role is built on, and which install profile (see hyperv_manager._install_profile)
# is used to make that image.
ROLE_KEY = {"router": "server-core", "domain_controller": "server-desktop",
            "storage": "server-desktop", "workstation": "client"}
BUILD_ROLE = {"server-core": "router", "server-desktop": "domain_controller", "client": "workstation"}

_SUFFIX = {"server-core": "Core", "server-desktop": "Desk", "client": "Clnt"}
_MAX_NETBIOS = 15

# Free disk space the work VM needs while it installs (dynamic disks: this is measured use, not the cap).
_NEED_FREE_GB = {"server-core": 15, "server-desktop": 25, "client": 30}
_MINUTES_TO_INSTALL = {"server-core": 15, "server-desktop": 25, "client": 40}


# ── Configuration and names ──────────────────────────────────────────────────

def enabled() -> bool:
    return bool(cl.get_golden_config().get("enabled"))


def configured_keys() -> list[str]:
    """The images this lab uses: golden_images.images (a list), or every image when it is not given.
    A role whose image is not listed installs Windows from the ISO like it does with golden images off."""
    listed = cl.get_golden_config().get("images")
    if not isinstance(listed, list):
        return list(KEYS)
    return [k for k in KEYS if k in listed]


def key_for_role(role: str) -> str | None:
    """The image a VM of this role is built on, or None when the lab does not use one for it."""
    key = ROLE_KEY.get(role)
    return key if key in configured_keys() else None


def uses_image(role: str) -> bool:
    """True when golden images are on AND this role is built on one."""
    return enabled() and key_for_role(role) is not None


def _work_vm_name(suffix: str) -> str:
    name = f"{cl.get_lab_id().capitalize()}Gold{suffix}"
    if len(name) > _MAX_NETBIOS:
        raise cl.ConfigError(f"lab_id '{cl.get_lab_id()}' is too long for golden-image VM names "
                             f"('{name}' would be over {_MAX_NETBIOS} characters, the Windows computer-name limit)")
    return name


def vm_name(key: str) -> str:
    """The reserved name of the VM that builds image `key`, e.g. AcmeGoldCore."""
    return _work_vm_name(_SUFFIX[key])


def test_vm_name() -> str:
    return _work_vm_name("Test")


def vm_names() -> list[str]:
    """Every reserved work-VM name (empty if the lab id is too long to make valid ones)."""
    try:
        return [vm_name(k) for k in KEYS] + [test_vm_name()]
    except cl.ConfigError:
        return []


def keys_for(names=None) -> list[str]:
    """The images needed by the named lab VMs (default: the router, domain controller and workstation)."""
    by_name = {v["name"]: v.get("role") for v in cl.get_vms()}
    if names is None:
        roles = ["router", "domain_controller", "workstation"]
    else:
        roles = [by_name[n] for n in names if n in by_name]
    out = []
    for r in roles:
        k = key_for_role(r)
        if k and k not in out:
            out.append(k)
    return out


def build_order(keys) -> list[str]:
    """The order to build images in: Windows 11 first.  It is the longest and the one most likely to be
    unusable (an evaluation ISO that really is expired), so a bad ISO is found in minutes.  (Caveat found live:
    a fresh Windows 11 evaluation also looks expired offline until it activates, so see usable_license.)"""
    return sorted(keys, key=lambda k: (k != "client", KEYS.index(k)))


def golden_dir() -> Path:
    return Path(cl.get_golden_dir())


def vhd_path(key: str) -> Path:
    return golden_dir() / f"{key}.vhdx"


def meta_path(key: str) -> Path:
    return golden_dir() / f"{key}.json"


def disk_gb(key: str) -> int:
    """Size of the image's system disk: the largest the config asks of any VM built on it.
    (A differencing disk cannot be larger than its parent, so the image is made big enough for all.)"""
    sizes = [int(v.get("disk_gb", 60)) for v in cl.get_vms() if ROLE_KEY.get(v.get("role")) == key]
    return max(sizes) if sizes else 60


def ram_gb(key: str) -> int:
    sizes = [int(v.get("ram_gb", 2)) for v in cl.get_vms() if ROLE_KEY.get(v.get("role")) == key]
    return max(sizes + ([4] if key == "client" else [2]))      # Windows 11 Setup needs 4 GB


def _profile(key: str):
    from core import hyperv_manager as hv
    return hv._install_profile(BUILD_ROLE[key])               # (iso, flavor, image index)


def signature(key: str) -> dict:
    """What an image built NOW would be made from; compared with what the existing one was made from."""
    iso, _, index = _profile(key)
    size = mtime = None
    if os.path.isfile(iso):
        size, mtime = os.path.getsize(iso), int(os.path.getmtime(iso))
    return {"iso": os.path.basename(iso), "iso_size": size, "iso_mtime": mtime,
            "image_index": index, "disk_gb": disk_gb(key)}


# ── Status (pure core + thin readers) ────────────────────────────────────────

def evaluate(meta: dict | None, want: dict, vhd_exists: bool) -> dict:
    """
    {'state': missing|ready|stale, 'usable': bool, 'reasons': [...]}.  Pure.
    stale = still usable unless the reason says otherwise; the reasons explain how it differs.
    """
    if not vhd_exists:
        return {"state": "missing", "usable": False, "reasons": ["not built yet"]}
    if not meta:
        return {"state": "stale", "usable": False,
                "reasons": ["the disk has no build record (it was not made by this tool, or the build never finished)"]}
    reasons, usable = [], True
    if meta.get("image_index") != want["image_index"]:
        reasons.append("it holds a different Windows edition than the config now asks for")
        usable = False
    built_gb = meta.get("disk_gb")
    if built_gb != want["disk_gb"]:
        reasons.append(f"built with a {built_gb} GB disk; the config now asks for {want['disk_gb']} GB")
        if want["disk_gb"] > (built_gb or 0):
            usable = False                       # a differencing disk cannot be larger than its parent
    # Without the ISO on this machine (an image copied from another host) there is nothing to compare.
    if want["iso_size"] is not None and \
            (meta.get("iso"), meta.get("iso_size"), meta.get("iso_mtime")) != (want["iso"], want["iso_size"], want["iso_mtime"]):
        reasons.append("the install ISO has changed since this image was built (rebuild to pick up the newer Windows)")
    return {"state": "stale" if reasons else "ready", "usable": usable, "reasons": reasons}


def read_meta(key: str) -> dict | None:
    try:
        return json.loads(meta_path(key).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_meta(key: str, data: dict) -> None:
    p = meta_path(key)
    ownership.assert_inside_project(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def status(key: str) -> dict:
    meta = read_meta(key)
    path = vhd_path(key)
    st = evaluate(meta, signature(key), path.is_file())
    st.update({"key": key, "title": TITLES[key], "path": str(path), "meta": meta or {},
               "used_gb": round(path.stat().st_size / 1024 ** 3, 1) if path.is_file() else 0.0})
    return st


def format_status(rows: list[dict]) -> list[str]:
    """Lines for `golden status`.  Pure."""
    out = [f"  {'IMAGE':<15} {'STATE':<8} {'BUILT (UTC)':<17} {'ON DISK':>8}  WINDOWS"]
    for r in rows:
        meta = r.get("meta") or {}
        built = (meta.get("built") or "")[:16].replace("T", " ")
        os_name = meta.get("os") or r["title"]
        used = f"{r['used_gb']:.1f} GB" if r["state"] != "missing" else "-"
        out.append(f"  {r['key']:<15} {r['state']:<8} {built or '-':<17} {used:>8}  {os_name}")
        for reason in (r["reasons"] if r["state"] == "stale" else []):       # 'missing' says it all in the STATE column
            out.append(f"  {'':<15} {'':<8} - {reason}")
    return out


def show_status() -> int:
    print()
    print("\n".join(format_status([status(k) for k in KEYS])))
    if not enabled():
        print('\n  Golden images are OFF ("golden_images": {"enabled": false}). Turn them on in the config to use them in builds.')
    else:
        unused = [k for k in KEYS if k not in configured_keys()]
        if unused:
            print(f"\n  Not used by this lab: {', '.join(unused)} (golden_images.images lists {', '.join(configured_keys()) or 'none'});"
                  " the VMs of those roles install Windows from the ISO.")
    print()
    return 0


def require_ready(key: str) -> Path:
    """The image's path, or GoldenError explaining why a VM cannot be built on it."""
    st = status(key)
    if st["state"] == "missing":
        raise GoldenError(f"golden image '{key}' has not been built; run  python main.py golden build {key}")
    if not st["usable"]:
        raise GoldenError(f"golden image '{key}' cannot be used: " + "; ".join(st["reasons"]) +
                          f".  Rebuild it:  python main.py golden build {key} --force")
    if st["state"] == "stale":
        log.warning(f"[GOLDEN] image '{key}' is out of date: " + "; ".join(st["reasons"]))
    return vhd_path(key)


# ── Building ─────────────────────────────────────────────────────────────────

def plan_build(facts: dict, key: str, force: bool, iso_ok: bool, free_disk_gb: float, leftover_files: bool = False,
               resumable: bool = False) -> list[str]:
    """Reasons a build of image `key` cannot start.  Pure.  `resumable`: an interrupted build left a VM
    of ours AND the saved state needed to carry on with it."""
    problems = []
    if not iso_ok and not resumable:
        problems.append(f"install media for '{key}' is missing (see install_media/README.md)")
    work = vm_name(key)
    present = {v["Name"]: v for v in facts.get("vms", [])}
    if work in present:
        if not present[work].get("Owned"):
            problems.append(f"a VM named {work} exists and is NOT owned by this lab; it will not be touched")
        elif not force and not resumable:
            problems.append(f"a leftover build VM {work} exists (an earlier build was interrupted and its saved state is gone); "
                            "add --force to remove it and start over")
    elif any(r.get("Name") == work for r in facts.get("registered", [])):
        problems.append(f"a broken VM record named {work} is registered; run 'python main.py doctor'")
    elif leftover_files and not force:
        problems.append(f"files from an interrupted build of '{key}' are in the way; add --force to clear them and start over")
    if free_disk_gb < _NEED_FREE_GB[key]:
        problems.append(f"only {free_disk_gb:.0f} GB free on the project drive; building '{key}' needs about {_NEED_FREE_GB[key]} GB")
    return problems


def children(key: str) -> list[str]:
    """Names of this tool's VMs whose system disk is built on image `key` (asks Hyper-V).

    The image folder is shared by every lab on the host, so this looks at the VMs of ALL of this tool's labs, not
    just the active one: a lab must not rebuild or delete an image that another lab's VMs still sit on."""
    if not vhd_path(key).is_file():
        return []
    out = run_ps(render("host/golden_children", path=str(vhd_path(key)), owned=ownership.ps_tool_owned()),
                 return_output=True, quiet=True, timeout=120)
    return [ln.strip() for ln in (out or "").splitlines() if ln.strip()]


def _vm_state(name: str) -> str | None:
    from core import hyperv_manager as hv
    rec = hv.vm_record(name)
    return rec.get("State") if rec else None


def wait_until_off(name: str, timeout_minutes: int, poll: int = 10, state=_vm_state,
                   sleep=time.sleep, now=time.time) -> bool:
    deadline = now() + timeout_minutes * 60
    while now() < deadline:
        if state(name) == "Off":
            return True
        sleep(poll)
    return state(name) == "Off"


def _sysprep(name: str, minutes: int = 25) -> None:
    from core import hyperv_manager as hv
    try:
        hv.exec_in_vm(name, render("guest/golden_prepare"), timeout=minutes * 60)
    except RuntimeError as e:
        if "sysprep exited with code" in str(e):
            raise GoldenError(f"Sysprep failed in {name}: {_sysprep_log(name)}") from e
        # Anything else is most likely the session ending because Sysprep powered the VM off.
        log.info(f"[GOLDEN] {name}: the session ended during Sysprep (expected when it shuts the VM down)")
    if not wait_until_off(name, minutes):
        raise GoldenError(f"{name} did not power off after Sysprep: {_sysprep_log(name)}")


def _sysprep_log(name: str) -> str:
    from core import hyperv_manager as hv
    try:
        return hv.exec_in_vm(name, render("probes/golden_sysprep_log"), return_output=True, timeout=90) or "(no log)"
    except Exception as e:
        return f"(could not read its log: {str(e).strip().splitlines()[-1][:160]})"


def _license_after_boot(name: str, tries: int = 6, delay: int = 20, sleep=None) -> dict:
    """A guest that has only just finished first boot can report an unsettled license for a moment."""
    from core import hyperv_manager as hv
    sleep = sleep or time.sleep
    lic = hv.license_state(name)
    for _ in range(tries - 1):
        if usable_license(lic):
            break
        sleep(delay)
        lic = hv.license_state(name)
    return lic


def usable_license(lic: dict) -> bool:
    """Activated (status 1) or in the out-of-box grace period (status 2, time left).  An image work VM is
    OFFLINE, so a fresh Server evaluation is always in grace.  Status 5 is refused, but note that a fresh
    Windows 11 evaluation also reads as 5 until it activates online (found live; it has no grace), which an
    offline work VM can never do, so the Windows 11 image cannot be validated this way (see GoldenError below)."""
    return bool(lic.get("ok") or lic.get("in_grace"))


# ── An interrupted build can be resumed ──────────────────────────────────────
# The work VM's administrator password exists only for this build.  It is kept in .secrets/ (the folder the
# lab's own passwords use: gitignored, restricted to this Windows account) for as long as the work VM
# exists, so a build that is interrupted (Ctrl-C, a crash, a reboot) can carry on instead of repeating a
# 15-40 minute install; it is deleted the moment the image is captured.

def _work_state_path(key: str) -> Path:
    return credentials.store_path().parent / f"{cl.get_lab_id()}-golden-{key}.json"


def _read_work_state(key: str) -> dict | None:
    try:
        data = json.loads(_work_state_path(key).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("password") or data.get("stage") not in ("created", "sysprep"):
        return None
    from utils.powershell_runner import register_secret
    register_secret(data["password"])
    return data


def _write_work_state(key: str, data: dict) -> None:
    p = _work_state_path(key)
    ownership.assert_inside_project(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    credentials._restrict_to_current_user(p.parent)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, p)


def _clear_work_state(key: str) -> None:
    try:
        _work_state_path(key).unlink()
    except FileNotFoundError:
        pass


def _make_writable(path: Path) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def _work_vm(key: str, name: str) -> dict:
    return {"name": name, "role": BUILD_ROLE[key], "ram_gb": ram_gb(key), "cpu": 2, "disk_gb": disk_gb(key),
            "network": None, "uplink": False}            # offline: no switch, no uplink


def _remove_work_vm(name: str) -> None:
    from core import teardown
    teardown._remove_vm(name)                            # ownership-checked; deletes its disks under LabVMs only


def _clear_leftovers(name: str, lab_root: str, key: str | None = None) -> None:
    from core import hyperv_manager as hv
    rec = hv.vm_record(name)
    if rec:
        _remove_work_vm(name)
    if key:
        _clear_work_state(key)
    leftover = Path(lab_root) / name
    if leftover.exists():
        ownership.assert_inside_project(leftover)
        shutil.rmtree(leftover, ignore_errors=True)
    unattend = Path(cl.get_unattend_dir()) / name
    if unattend.exists():
        ownership.assert_inside_project(unattend)
        shutil.rmtree(unattend, ignore_errors=True)


def build_image(key: str, force: bool = False, dry_run: bool = False, ram_headroom_gb: int | None = None,
                facts: dict | None = None) -> int:
    """Install, Sysprep and capture one image.  Returns 0 on success (or nothing to do), 1 on a refusal."""
    from core import hyperv_manager as hv
    from core.preflight import host_facts, check_ram_need
    if key not in KEYS:
        raise GoldenError(f"unknown image '{key}' (choose from: {', '.join(KEYS)})")
    st = status(key)
    if st["state"] != "missing" and not force:
        print(f"  {key}: already built ({st['state']}); use --force to build it again")      # asking for what exists is a no-op
        return 0
    facts = facts if facts is not None else host_facts()
    iso = _profile(key)[0]
    free_gb = shutil.disk_usage(cl.PROJECT_ROOT).free / 1024 ** 3
    work = vm_name(key)
    leftover = (Path(hv.LAB_ROOT) / work).exists()
    saved = _read_work_state(key)
    existing = next((v for v in facts.get("vms", []) if v["Name"] == work), None)
    resume = bool(saved and existing and existing.get("Owned") and not force)
    problems = plan_build(facts, key, force, os.path.isfile(iso), free_gb, leftover_files=leftover, resumable=resume)
    headroom = cl.get_preflight_config()["ram_headroom_gb"] if ram_headroom_gb is None else ram_headroom_gb
    already_running = bool(existing and existing.get("State") == "Running")
    ram = check_ram_need(facts, 0 if already_running else ram_gb(key), headroom, what=f"the '{key}' build VM")
    if ram.status == "FAIL":
        problems.append(ram.detail)
    if st["state"] != "missing":                          # --force over an existing image
        users = children(key)
        if users:
            problems.append(f"VMs are built on image '{key}' ({', '.join(users)}); destroy the lab(s) they belong to before rebuilding the image")
    if problems:
        for p in problems:
            print(f"  ! {key}: {p}")
        return 1

    print(f"\n  Golden image '{key}': {TITLES[key]}")
    print(f"  Build VM {work} (offline, {ram_gb(key)} GB RAM, {disk_gb(key)} GB disk); about {_MINUTES_TO_INSTALL[key]} minutes.")
    if resume:
        print(f"  Resuming the interrupted build (stage: {saved['stage']}).")
    if dry_run:
        print("  Dry run: nothing was created.\n")
        return 0

    started = time.time()
    stage = saved["stage"] if resume else "created"
    password = saved["password"] if resume else credentials.generate_password()      # throwaway: this build only
    os_info = saved.get("os_info", "") if resume else ""
    hv.create_lab_directory()
    if not resume:
        if force:
            _clear_leftovers(work, hv.LAB_ROOT, key)
        _write_work_state(key, {"password": password, "stage": "created"})
    try:
        with credentials.session_override({"admin_password": password}):
            if not resume:
                hv.create_vm_from(_work_vm(key, work), password=password)
                hv.start_vm(work, first_boot=True)
            if stage == "sysprep":
                # Sysprep already ran: never start the VM again (that would spend the generalization).
                print("  Sysprep was already started; waiting for the VM to power off.")
                if not wait_until_off(work, 25):
                    raise GoldenError(f"{work} is still running after Sysprep: {_sysprep_log(work)}")
            else:
                if resume and _vm_state(work) == "Off":
                    hv.start_vm(work, first_boot=True)
                hv.wait_for_install(work, timeout_minutes=_MINUTES_TO_INSTALL[key] * 3)
                os_info = hv.exec_in_vm(work, render("probes/os_info"), return_output=True, timeout=90).strip().splitlines()[-1]
                lic = _license_after_boot(work)
                if not usable_license(lic):
                    raise GoldenError(f"Windows in the new image is not in good standing (license status {lic['status']}, "
                                      f"{lic['name']}). Either the install ISO really is expired, or this is a Windows 11 evaluation "
                                      "that has not activated yet: that looks exactly the same, and this build VM is offline by design "
                                      "so it cannot activate to find out (a normal lab build can: 'python main.py activate'). "
                                      "See install_media/README.md.")
                print(f"  Installed: {os_info}; capturing it (Sysprep)...")
                _write_work_state(key, {"password": password, "stage": "sysprep", "os_info": os_info})
                _sysprep(work)
        _capture(key, work, os_info)
    except Exception:
        print(f"\n  ! The build of '{key}' did not finish. The build VM {work} was left in place; run the same command "
              f"again to resume it, or add --force to remove it and start over.\n")
        raise
    mins = int((time.time() - started) // 60)
    print(f"  Golden image '{key}' ready in {mins} min: {vhd_path(key)}\n")
    return 0


def _capture(key: str, work: str, os_info: str) -> None:
    """The build VM is Off and generalized: keep its disk as the image, drop the VM around it."""
    from core import hyperv_manager as hv
    run_ps(render("host/remove_vm_keep_disks", name=work, owned=ownership.ps_owned("$vm")), timeout=120)
    ownership.forget("vm", work)
    src = ownership.assert_inside_project(Path(hv.LAB_ROOT) / work / f"{work}.vhdx")
    dest = ownership.assert_inside_project(vhd_path(key))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        _make_writable(dest)
        dest.unlink()
    shutil.move(str(src), str(dest))
    os.chmod(dest, stat.S_IREAD)                         # the parent of differencing disks must never change
    for leftover in (Path(hv.LAB_ROOT) / work, Path(cl.get_unattend_dir()) / work):
        if leftover.exists():
            ownership.assert_inside_project(leftover)
            shutil.rmtree(leftover, ignore_errors=True)
    _write_meta(key, {**signature(key), "key": key, "os": os_info.replace("|", " "),
                      "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "generalized": True})
    _clear_work_state(key)                               # the throwaway password has done its job


# ── Checking an image ────────────────────────────────────────────────────────

def _same_path(a, b) -> bool:
    """Windows paths compare without regard to case or slash direction."""
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def verify_image(key: str, ram_headroom_gb: int | None = None, facts: dict | None = None) -> int:
    """
    Boot a throwaway VM from the image and prove it comes up: first boot finishes unattended,
    the computer is named as asked, the administrator password works, Windows is licensed and
    the disk really is a differencing disk on the image.  Then the VM is removed.
    """
    from core import hyperv_manager as hv
    from core.preflight import host_facts, check_ram_need
    if key not in KEYS:
        raise GoldenError(f"unknown image '{key}' (choose from: {', '.join(KEYS)})")
    try:
        parent = require_ready(key)
    except GoldenError as e:
        print(f"  ! {e}")
        return 1
    facts = facts if facts is not None else host_facts()
    test = test_vm_name()
    present = {v["Name"]: v for v in facts.get("vms", [])}
    headroom = cl.get_preflight_config()["ram_headroom_gb"] if ram_headroom_gb is None else ram_headroom_gb
    ram = check_ram_need(facts, ram_gb(key), headroom, what="the test VM")
    problems = [ram.detail] if ram.status == "FAIL" else []
    if test in present:
        problems.append(f"a VM named {test} already exists ({'ours, left from an earlier check; remove it with: python main.py destroy' if present[test].get('Owned') else 'NOT ours; it will not be touched'})")
    if problems:
        for p in problems:
            print(f"  ! {key}: {p}")
        return 1

    print(f"\n  Checking golden image '{key}' with a throwaway VM ({test}, offline)...")
    password = credentials.generate_password()
    started = time.time()
    results: list[tuple[str, bool, str]] = []
    try:
        with credentials.session_override({"admin_password": password}):
            hv.create_vm_from(_work_vm(key, test), parent_vhd=str(parent), golden_key=key, password=password)
            hv.start_vm(test, first_boot=False)
            hv.wait_for_install(test, timeout_minutes=30)
            results.append(("first boot finished unattended; computer name and administrator password applied", True, ""))
            lic = _license_after_boot(test)
            results.append(("Windows license usable (activated, or in its out-of-box grace period while offline)",
                            usable_license(lic), f"status {lic['status']}, {lic['name']}"))
            info = run_ps_json(render("host/vhd_info", path=str(Path(hv.LAB_ROOT) / test / f"{test}.vhdx")), timeout=60) or {}
            on_image = bool(info.get("Parent")) and _same_path(info["Parent"], parent)
            results.append(("disk is a differencing disk on the golden image", info.get("Type") == "Differencing" and on_image,
                            f"{info.get('Type')}, parent {'matches' if on_image else 'DIFFERS'}"))
    except Exception as e:
        results.append(("first boot", False, str(e).strip().splitlines()[-1][:200] if str(e).strip() else type(e).__name__))
    finally:
        try:
            _remove_work_vm(test)
            for d in (Path(hv.LAB_ROOT) / test, Path(cl.get_unattend_dir()) / test):
                if d.exists():
                    ownership.assert_inside_project(d)
                    shutil.rmtree(d, ignore_errors=True)
        except Exception as e:                           # report it, do not hide the check results
            results.append(("throwaway VM removed", False, str(e).strip().splitlines()[-1][:200]))
    for label, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  -  {detail}" if detail else ""))
    ok_all = all(ok for _, ok, _ in results)
    print(f"\n  Image '{key}' {'is healthy' if ok_all else 'FAILED the check'} ({int(time.time() - started)}s).\n")
    return 0 if ok_all else 1


# ── Removing an image ────────────────────────────────────────────────────────

def delete_image(key: str, assume_yes: bool = False, dry_run: bool = False, input_fn=input) -> int:
    if key not in KEYS:
        raise GoldenError(f"unknown image '{key}' (choose from: {', '.join(KEYS)})")
    if status(key)["state"] == "missing":
        print(f"  Image '{key}' does not exist; nothing to delete.")
        return 0
    users = children(key)
    if users:
        print(f"  ! Image '{key}' is in use: {', '.join(users)} are built on it. Destroy the lab(s) they belong to first.")
        return 1
    print(f"\n  Delete golden image '{key}' ({vhd_path(key)}); a new one costs a full Windows install.")
    if dry_run:
        print("  Dry run: nothing was deleted.\n")
        return 0
    if not assume_yes and input_fn(f"  Type '{key}' to confirm: ").strip() != key:
        print("  Cancelled. Nothing was changed.\n")
        return 1
    for p in (vhd_path(key), meta_path(key)):
        ownership.assert_inside_project(p)
        if p.exists():
            _make_writable(p)
            p.unlink()
    print(f"  Deleted '{key}'.\n")
    return 0


# ── Used by `build` ──────────────────────────────────────────────────────────

def ensure_for_lab(names=None, ram_headroom_gb: int | None = None) -> None:
    """With golden images enabled, make sure every image the lab needs exists (building missing ones)."""
    if not enabled():
        return
    for key in build_order(keys_for(names)):
        if status(key)["state"] == "missing":
            print(f"\n  Golden image '{key}' is not built yet: building it now (one time).")
            if build_image(key, ram_headroom_gb=ram_headroom_gb) != 0:
                raise GoldenError(f"could not build golden image '{key}'")
        require_ready(key)
