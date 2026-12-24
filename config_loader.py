"""
config_loader.py — Single source of truth for all configuration.
Paths are resolved relative to the project root (this file's parent directory)
so the tool works regardless of where it is cloned or what CWD is set to.
"""

import json
from pathlib import Path

# Project root = directory containing this file
PROJECT_ROOT = Path(__file__).resolve().parent

# Config is always next to this file
CONFIG_PATH = PROJECT_ROOT / "ACME_Automation_Steps.json"

_cache = None


def load_config():
    global _cache
    if _cache is None:
        if not CONFIG_PATH.exists():
            raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            _cache = json.load(f)
    return _cache


def reload_config():
    global _cache
    _cache = None
    return load_config()


class ConfigError(ValueError):
    """The configuration asks for something this tool refuses to do."""


def is_within_project(path) -> bool:
    """True if `path` resolves to somewhere inside the project folder."""
    try:
        Path(path).resolve().relative_to(PROJECT_ROOT)
        return True
    except ValueError:
        return False


def _abs(relative_or_absolute: str) -> str:
    """
    Return an absolute path, resolved against the project root if relative.

    CONTAINMENT: every path this tool reads or writes must stay inside the
    project folder.  A config value that resolves anywhere else (an absolute
    path to another drive, a '..' escape, a symlink out) is rejected.
    """
    p = Path(relative_or_absolute)
    p = (p if p.is_absolute() else PROJECT_ROOT / p).resolve()
    if not is_within_project(p):
        raise ConfigError(
            f"Path '{relative_or_absolute}' resolves to '{p}', which is outside "
            f"the project folder '{PROJECT_ROOT}'. Use a path relative to the project."
        )
    return str(p)


# ------------------------------------------------------------------ PATHS ---

def get_paths():
    return load_config().get("paths", {})


def get_lab_root():
    return _abs(get_paths().get("lab_root", "LabVMs"))


def get_unattend_dir():
    return _abs(get_paths().get("unattend_dir", "temp_unattend"))


def get_golden_config() -> dict:
    """golden_images: {enabled, dir}.  Off unless the config turns it on (see core/golden.py)."""
    cfg = {"enabled": False, "dir": "golden"}
    cfg.update({k: v for k, v in load_config().get("golden_images", {}).items() if not k.startswith("_")})
    return cfg


def get_golden_dir():
    return _abs(get_golden_config()["dir"])


def get_log_dir():
    return _abs(get_paths().get("log_dir", "logs"))


# --------------------------------------------------------- INSTALL MEDIA ---

def get_install_media():
    return load_config().get("install_media", {})


def get_server_iso():
    v = get_install_media().get("server_iso", "")
    return _abs(v) if v else str(PROJECT_ROOT / "install_media" / "SERVER_EVAL_x64FRE_en-us.iso")


def get_win11_iso():
    v = get_install_media().get("windows_iso", "")
    return _abs(v) if v else str(PROJECT_ROOT / "install_media" / "Windows_11_Eval.iso")


# ------------------------------------------------------------ ENVIRONMENT ---

def get_environment():
    return load_config().get("environment", {})


def get_domain_config():
    env = get_environment()
    return {
        "name":    env.get("domain_name",  "ad.acme.edu"),
        "netbios": env.get("netbios_name", "ACME"),
    }


def get_network_config():
    return get_environment().get("network", {})


# --------------------------------------------------------------- PASSWORDS ---
# Passwords are generated per build and stored in .secrets/ (see core/credentials.py).
# A literal value in the config still works; "@generate" or a missing field means generated.

GENERATE = "@generate"


def _is_generated(raw) -> bool:
    return raw is None or str(raw).strip() in ("", GENERATE)


def _resolve_password(raw, key: str) -> str:
    from core import credentials
    override = credentials.overridden(key)       # a throwaway value for this process only (golden image builds)
    if override is not None:
        return override
    if _is_generated(raw):
        return credentials.get(key)
    from utils.powershell_runner import register_secret
    register_secret(raw)
    return str(raw)


def get_admin_password():
    return _resolve_password(get_environment().get("admin_password"), "admin_password")


def get_safe_mode_password():
    return _resolve_password(get_environment().get("safe_mode_password"), "safe_mode_password")


def get_user_password(user: dict) -> str:
    return _resolve_password(user.get("password"), f"user:{user['username']}")


def generated_credential_keys() -> list:
    """Credential keys (see core/credentials.py) that the config asks to have generated."""
    env = get_environment()
    keys = [f for f in ("admin_password", "safe_mode_password") if _is_generated(env.get(f))]
    keys += [f"user:{u['username']}" for u in get_users() if _is_generated(u.get("password"))]
    return keys


def explicit_password_settings() -> list:
    """Config fields that hold a LITERAL password (these are public if the config is committed)."""
    found = []
    env = get_environment()
    for field in ("admin_password", "safe_mode_password"):
        if not _is_generated(env.get(field)):
            found.append(f"environment.{field}")
    for u in load_config().get("active_directory", {}).get("users", []):
        if not _is_generated(u.get("password")):
            found.append(f"user {u.get('username')}")
    return found


# --------------------------------------------------------------- HYPER-V ---

def get_hyperv_config():
    return load_config().get("hyperv", {})


def get_lab_id():
    """Short id used to tag every Hyper-V object this lab creates."""
    return get_hyperv_config().get("lab_id", "acme")


def get_internal_switch():
    """Name of the lab's PRIVATE switch."""
    return get_hyperv_config().get("internal_switch", "AcmeBusiness")


def get_uplink_switch_name():
    return get_hyperv_config().get("uplink_switch", "Default Switch")


def get_uplink_switch_id():
    """Well-known GUID of Hyper-V's built-in Default Switch (name can be localized)."""
    return get_hyperv_config().get("uplink_switch_id", "C08CB7B8-9B3C-408E-8E30-5E16A3AEB444")


def get_preflight_config():
    cfg = load_config().get("preflight", {})
    return {
        "min_free_gb":     int(cfg.get("min_free_gb", 80)),
        "ram_headroom_gb": get_ram_headroom_gb(),
    }


# ------------------------------------------------------ RESOURCE PROFILES ---
# The same lab at different memory sizes (see core/profiles.py).  "standard" is the VMs exactly as
# listed in virtual_machines; any other profile replaces ram_gb per ROLE and may change the RAM the
# host keeps for itself.  The profile is chosen by "resource_profile" in the config, or for one run
# by `--profile NAME`.  get_vms() returns the VMs AS THE ACTIVE PROFILE SIZES THEM, so preflight,
# start, verify and the golden images all follow it without knowing profiles exist.

STANDARD_PROFILE = "standard"
_profile_override = None


def set_profile_override(name) -> None:
    """Use profile `name` for this process (main.py --profile); None goes back to the config's choice."""
    global _profile_override
    if name is not None:
        get_resource_profile(name)               # ConfigError for a name that does not exist
    _profile_override = name


def get_resource_profile_name() -> str:
    return _profile_override or str(load_config().get("resource_profile") or STANDARD_PROFILE)


def get_resource_profiles() -> dict:
    """{name: {'description': str, 'ram_gb': {role: GB}, 'ram_headroom_gb': int or None}}; 'standard' always exists."""
    out = {STANDARD_PROFILE: {"description": "", "ram_gb": {}, "ram_headroom_gb": None}}
    for name, raw in (load_config().get("resource_profiles") or {}).items():
        if str(name).startswith("_") or not isinstance(raw, dict):
            continue
        out[str(name)] = {"description": str(raw.get("description", "")),
                          "ram_gb": dict(raw.get("ram_gb") or {}),
                          "ram_headroom_gb": raw.get("ram_headroom_gb")}
    return out


def get_resource_profile(name: str | None = None) -> dict:
    name = name or get_resource_profile_name()
    profiles = get_resource_profiles()
    if name not in profiles:
        raise ConfigError(f"unknown resource profile '{name}' (choose from: {', '.join(profiles)})")
    return profiles[name]


def apply_profile(vms: list, profile: dict) -> list:
    """The VMs as `profile` sizes them: ram_gb replaced per role.  Pure; `vms` itself is never changed."""
    sizes = profile.get("ram_gb") or {}
    if not sizes:
        return vms
    return [{**vm, "ram_gb": sizes[vm.get("role")]} if vm.get("role") in sizes else vm for vm in vms]


def get_ram_headroom_gb(profile_name: str | None = None) -> int:
    """RAM the host keeps for itself: the profile's own figure, else preflight.ram_headroom_gb."""
    own = get_resource_profile(profile_name)["ram_headroom_gb"]
    return int(own if own is not None else load_config().get("preflight", {}).get("ram_headroom_gb", 8))


# -------------------------------------------------------- VIRTUAL MACHINES --

def get_base_vms():
    """The VMs exactly as the config lists them (no profile applied)."""
    return load_config().get("virtual_machines", [])


def get_vms():
    """The lab's VMs as the ACTIVE resource profile sizes them."""
    return apply_profile(get_base_vms(), get_resource_profile())


def get_vm_by_role(role):
    for vm in get_vms():
        if vm.get("role") == role:
            return vm
    return {}


def get_vm_name(role):
    return get_vm_by_role(role).get("name", "")


def get_router_name():      return get_vm_name("router")
def get_dc_name():          return get_vm_name("domain_controller")
def get_workstation_name(): return get_vm_name("workstation")
def get_storage_vm_name():  return get_vm_name("storage")


# ------------------------------------------------------- ACTIVE DIRECTORY ---

def get_ous():
    return load_config().get("active_directory", {}).get("organizational_units", [])


def get_users():
    return load_config().get("active_directory", {}).get("users", [])


# ----------------------------------------------------------------- SHARES ---

def get_shares():
    return load_config().get("shared_folders", [])


def get_home_directories():
    return load_config().get("home_directories", [])


# ------------------------------------------------------------------ DHCP ----

def get_dhcp_config():
    return load_config().get("dhcp", {})


# ------------------------------------------------------------------- GPO ----

def get_gpo_config():
    return load_config().get("gpo", {})


def get_remote_desktop_config() -> dict:
    """remote_desktop: {enable, roles}.  Off unless the config turns it on (see infrastructure/remote_desktop.py)."""
    cfg = {"enable": False, "roles": ["domain_controller", "workstation"]}
    cfg.update({k: v for k, v in load_config().get("remote_desktop", {}).items() if not k.startswith("_")})
    cfg["roles"] = list(cfg["roles"] or [])
    return cfg


def get_security_baseline_config() -> dict:
    """security_baseline: {enabled, skip}.  Off unless the config turns it on (see infrastructure/security_baseline.py)."""
    cfg = {"enabled": False, "skip": []}
    cfg.update({k: v for k, v in load_config().get("security_baseline", {}).items() if not k.startswith("_")})
    cfg["skip"] = list(cfg["skip"] or [])
    return cfg


# ----------------------------------------------------------- DOMAIN JOIN ----

def get_domain_join():
    return load_config().get("domain_join", {})