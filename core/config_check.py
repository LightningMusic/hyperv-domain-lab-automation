"""
core/config_check.py - catch configuration mistakes BEFORE a build, not an hour into it.

The lab is defined by one JSON file that people edit (students, in a class).  A typo there used to
surface halfway through a build: an IP outside the subnet, an OU whose parent is missing, a
workstation that names a VM that does not exist.  validate() reads the config only - no host, no
Hyper-V - and returns every problem it finds, each with where it is and how to fix it.

    python main.py validate           # prints them; exit code 1 if there is any ERROR
    python main.py preflight / build  # run the same checks first (an ERROR stops the build)
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

REQUIRED_ROLES = ("router", "domain_controller", "workstation")
KNOWN_ROLES = REQUIRED_ROLES + ("storage",)
GOLDEN_IMAGE_KEYS = ("server-core", "server-desktop", "client")      # the same list as core/golden.py KEYS (a test keeps them equal)

# The least RAM each kind of VM can be installed and run with (GB).  A resource profile may shrink the
# lab, but not below these: Windows 11 Setup refuses 3 GB, and Server with a desktop wants 2 GB.
MIN_RAM_GB = {"router": 1, "domain_controller": 2, "workstation": 4, "storage": 2}
MIN_RAM_WHY = {"router": "Windows Server Core", "domain_controller": "Windows Server with Desktop Experience",
               "workstation": "Windows 11", "storage": "Windows Server with Desktop Experience"}

_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,13}[A-Za-z0-9])?$")          # NetBIOS: <= 15, no leading/trailing '-'
_DNS_NAME = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}$")
_SAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$")                               # sAMAccountName: <= 20, no \ / [ ] : ; | = , + * ? < > "
_SWITCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_LAB_ID = re.compile(r"^[a-z][a-z0-9-]{0,7}$")


@dataclass
class Issue:
    level: str        # ERROR | WARN
    where: str
    message: str


def _whole(value, default: int) -> int:
    """`value` as a whole number, or `default` when it is absent or not one (that is reported elsewhere)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _ip(value):
    try:
        return ipaddress.ip_address(str(value))
    except ValueError:
        return None


def validate(cfg: dict) -> list[Issue]:
    """Every problem in `cfg`.  Pure: the same config always gives the same answer."""
    issues: list[Issue] = []

    def err(where, msg):
        issues.append(Issue("ERROR", where, msg))

    def warn(where, msg):
        issues.append(Issue("WARN", where, msg))

    env = cfg.get("environment") or {}
    net = env.get("network") or {}
    hv = cfg.get("hyperv") or {}
    vms = cfg.get("virtual_machines") or []
    ad = cfg.get("active_directory") or {}
    dhcp = cfg.get("dhcp") or {}

    for section in ("environment", "hyperv", "virtual_machines", "active_directory", "dhcp"):
        if not cfg.get(section):
            err(section, f"the '{section}' section is missing or empty")

    # ── Lab identity ─────────────────────────────────────────────────────────
    lab_id = hv.get("lab_id", "acme")
    if not _LAB_ID.match(str(lab_id)):
        err("hyperv.lab_id", f"'{lab_id}' must be 1-8 characters: lower-case letters, digits or '-', starting with a letter "
                             "(it tags every Hyper-V object and names the golden-image work VMs)")
    sw = hv.get("internal_switch", "AcmeBusiness")
    if not _SWITCH.match(str(sw)):
        err("hyperv.internal_switch", f"'{sw}' is not a usable switch name")
    if sw == hv.get("uplink_switch", "Default Switch"):
        err("hyperv.internal_switch", "the lab switch must not be the uplink switch: the lab switch is Private and the uplink "
                                      "is Hyper-V's Default Switch")

    domain = env.get("domain_name", "")
    netbios = env.get("netbios_name", "")
    if not _DNS_NAME.match(str(domain)):
        err("environment.domain_name", f"'{domain}' is not a valid DNS name (e.g. ad.acme.edu)")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9-]{0,14}$", str(netbios)):
        err("environment.netbios_name", f"'{netbios}' must be 1-15 letters, digits or '-'")

    # ── Network ──────────────────────────────────────────────────────────────
    subnet = None
    try:
        subnet = ipaddress.ip_network(str(net.get("subnet", "")), strict=False)
        if subnet.version != 4 or subnet.prefixlen > 29 or subnet.prefixlen < 16:
            err("environment.network.subnet", f"{subnet} must be an IPv4 network between /16 and /29")
            subnet = None
        elif not subnet.is_private:
            err("environment.network.subnet", f"{subnet} is a public range; use a private one (192.168.x.x, 10.x.x.x, 172.16-31.x.x)")
    except ValueError:
        err("environment.network.subnet", f"'{net.get('subnet')}' is not a network like 192.168.4.0/24")

    def in_subnet(where, value, what):
        ip = _ip(value)
        if ip is None:
            err(where, f"{what} '{value}' is not an IPv4 address")
            return None
        if subnet is not None and ip not in subnet:
            err(where, f"{what} {ip} is outside the lab subnet {subnet}")
        elif subnet is not None and ip in (subnet.network_address, subnet.broadcast_address):
            err(where, f"{what} {ip} is the subnet's network/broadcast address")
        return ip

    gateway = in_subnet("environment.network.gateway", net.get("gateway"), "gateway")
    dns_primary = in_subnet("environment.network.dns_primary", net.get("dns_primary"), "DNS server")

    # ── Virtual machines ─────────────────────────────────────────────────────
    names, ips, by_role = {}, {}, {}
    for i, vm in enumerate(vms):
        where = f"virtual_machines[{i}]" + (f" ({vm.get('name')})" if vm.get("name") else "")
        name, role = vm.get("name"), vm.get("role")
        if not name or not _HOSTNAME.match(str(name)):
            err(where, f"name '{name}' must be a Windows computer name: 1-15 letters, digits or '-'")
        elif name.lower() in names:
            err(where, f"name '{name}' is used twice")
        else:
            names[name.lower()] = vm
        if role not in KNOWN_ROLES:
            err(where, f"role '{role}' is not one of {', '.join(KNOWN_ROLES)}")
        else:
            by_role.setdefault(role, []).append(vm)
        if vm.get("generation", 2) != 2:
            err(where, "only generation 2 VMs are supported (UEFI, Secure Boot, TPM)")
        for field, low in (("cpu", 1), ("ram_gb", 1), ("disk_gb", 20)):
            v = vm.get(field, low)
            if not isinstance(v, int) or isinstance(v, bool) or v < low:
                err(where, f"{field} must be a whole number of at least {low}")
        if role in ("domain_controller", "router", "storage") and _whole(vm.get("ram_gb"), 99) < MIN_RAM_GB[role]:
            err(where, f"{MIN_RAM_WHY[role]} needs at least {MIN_RAM_GB[role]} GB RAM")
        for j, extra in enumerate(vm.get("additional_disks_gb", []) or []):
            if not isinstance(extra, int) or isinstance(extra, bool) or extra < 1:
                err(where, f"additional_disks_gb[{j}] must be a whole number of GB")
        if vm.get("network", sw) != sw:
            err(where, f"network '{vm.get('network')}' is not the lab switch '{sw}'")
        ip = in_subnet(where, vm.get("ip"), "ip") if vm.get("ip") else None
        if vm.get("ip") and ip is not None:
            if str(ip) in ips:
                err(where, f"ip {ip} is also used by {ips[str(ip)]}")
            ips[str(ip)] = name
        if role != "router" and vm.get("gateway") and gateway and _ip(vm["gateway"]) != gateway:
            err(where, f"gateway {vm['gateway']} differs from the lab gateway {gateway}")

    for role in REQUIRED_ROLES:
        if role not in by_role:
            err("virtual_machines", f"no VM has the role '{role}' (the build needs a router, a domain controller and a workstation)")
    for role in ("router", "domain_controller"):
        if len(by_role.get(role, [])) > 1:
            err("virtual_machines", f"more than one '{role}': the build supports exactly one")
    router = (by_role.get("router") or [{}])[0]
    dc = (by_role.get("domain_controller") or [{}])[0]
    if router and gateway and router.get("ip") and _ip(router["ip"]) != gateway:
        err("environment.network.gateway", f"gateway {gateway} is not the router's address ({router['ip']})")
    if dc and dns_primary and dc.get("ip") and _ip(dc["ip"]) != dns_primary:
        err("environment.network.dns_primary", f"DNS server {dns_primary} is not the domain controller's address ({dc['ip']})")
    for ws in by_role.get("workstation", []):          # a workstation's ip is its DHCP RESERVATION, not a fixed address
        if _whole(ws.get("ram_gb"), 4) < 4 or _whole(ws.get("cpu"), 2) < 2:
            err(f"virtual_machines ({ws.get('name')})", "Windows 11 needs at least 2 CPUs and 4 GB RAM (preflight checks this too)")

    # ── DHCP ─────────────────────────────────────────────────────────────────
    start = in_subnet("dhcp.start_ip", dhcp.get("start_ip"), "start_ip")
    end = in_subnet("dhcp.end_ip", dhcp.get("end_ip"), "end_ip")
    if start and end and start >= end:
        err("dhcp", f"start_ip {start} must be below end_ip {end}")
    excluded = []                                       # (low, high) address pairs
    for j, ex in enumerate(dhcp.get("exclusions", []) or []):
        a, _, b = str(ex).partition("-")
        lo, hi = _ip(a.strip()), _ip(b.strip() or a.strip())
        if lo is None or hi is None or lo > hi:
            err(f"dhcp.exclusions[{j}]", f"'{ex}' must look like 192.168.4.1-192.168.4.49 (low to high)")
        elif subnet is not None and (lo not in subnet or hi not in subnet):
            err(f"dhcp.exclusions[{j}]", f"'{ex}' is outside the lab subnet {subnet}")
        else:
            excluded.append((lo, hi))
    workstations = {v.get("name") for v in by_role.get("workstation", [])}
    for k, owner in ips.items():
        addr = _ip(k)
        inside = bool(start and end and start <= addr <= end)
        if owner in workstations and start and end and not inside:
            err("dhcp", f"{owner}'s address {k} is its DHCP reservation, so it must be inside the scope {start}-{end}")
        elif owner not in workstations and inside and not any(lo <= addr <= hi for lo, hi in excluded):
            warn("dhcp", f"{k} ({owner}) has a fixed address inside the DHCP range {start}-{end} and no exclusion covers it; "
                         "the DHCP server could hand it to another machine")
    if dhcp.get("router") and gateway and _ip(dhcp["router"]) != gateway:
        err("dhcp.router", f"{dhcp['router']} differs from the lab gateway {gateway}")
    if dhcp.get("dns_server") and dns_primary and _ip(dhcp["dns_server"]) != dns_primary:
        err("dhcp.dns_server", f"{dhcp['dns_server']} differs from the DNS server {dns_primary}")
    if dhcp.get("dns_domain") and domain and str(dhcp["dns_domain"]).lower() != str(domain).lower():
        err("dhcp.dns_domain", f"'{dhcp['dns_domain']}' differs from the domain '{domain}'")
    if dhcp.get("subnet_mask") and subnet is not None:
        try:
            if ipaddress.ip_address(dhcp["subnet_mask"]) != subnet.netmask:
                err("dhcp.subnet_mask", f"{dhcp['subnet_mask']} does not match {subnet} (expected {subnet.netmask})")
        except ValueError:
            err("dhcp.subnet_mask", f"'{dhcp['subnet_mask']}' is not a subnet mask")

    # ── Active Directory ─────────────────────────────────────────────────────
    ous = ad.get("organizational_units") or []
    seen_ous = set()
    for j, ou in enumerate(ous):
        parts = str(ou).split("/")
        if not all(p.strip() and not re.search(r'[,\\/="<>;+#]', p) for p in parts):
            err(f"active_directory.organizational_units[{j}]", f"'{ou}' has an empty or illegal name part")
            continue
        parent = "/".join(parts[:-1])
        if parent and parent.lower() not in seen_ous:
            err(f"active_directory.organizational_units[{j}]",
                f"'{ou}' needs its parent '{parent}' listed BEFORE it (OUs are created in order)")
        if str(ou).lower() in seen_ous:
            err(f"active_directory.organizational_units[{j}]", f"'{ou}' is listed twice")
        seen_ous.add(str(ou).lower())
    users, seen_users = ad.get("users") or [], set()
    for j, u in enumerate(users):
        where = f"active_directory.users[{j}] ({u.get('username')})"
        un = u.get("username", "")
        if not _SAM.match(str(un)):
            err(where, f"username '{un}' must be 1-20 letters, digits, '.', '_' or '-'")
        elif un.lower() in seen_users:
            err(where, f"username '{un}' is used twice")
        seen_users.add(str(un).lower())
        if u.get("ou") and str(u["ou"]).lower() not in seen_ous:
            err(where, f"ou '{u['ou']}' is not in organizational_units")
        pw = u.get("password", "@generate")
        if pw not in (None, "", "@generate") and len(str(pw)) < 8:
            warn(where, "a literal password shorter than 8 characters will be rejected by the domain's password policy")

    # ── Shares, home folders, domain join ────────────────────────────────────
    share_names = set()
    for j, s in enumerate(cfg.get("shared_folders") or []):
        where = f"shared_folders[{j}] ({s.get('name')})"
        if not s.get("name") or str(s["name"]).lower() in share_names:
            err(where, "needs a name that is not used by another share")
        share_names.add(str(s.get("name", "")).lower())
        if not re.match(r"^[A-Za-z]:\\", str(s.get("path", ""))):
            err(where, f"path '{s.get('path')}' must be a drive path like E:\\PUB")
    dc_name = dc.get("name", "")
    for j, h in enumerate(cfg.get("home_directories") or []):
        where = f"home_directories[{j}] ({h.get('user')})"
        if str(h.get("user", "")).lower() not in seen_users:
            err(where, f"user '{h.get('user')}' is not in active_directory.users")
        m = re.match(r"^\\\\([^\\]+)\\", str(h.get("path", "")))
        if m and dc_name and m.group(1).lower() != str(dc_name).lower():
            err(where, f"path '{h.get('path')}' is on '{m.group(1)}', not on the domain controller '{dc_name}'")
    join = cfg.get("domain_join") or {}
    ws_names = {v.get("name", "").lower() for v in by_role.get("workstation", [])}
    for w in join.get("workstations", []) or []:
        if str(w).lower() not in ws_names:
            err("domain_join.workstations", f"'{w}' is not a workstation defined in virtual_machines")
    target = join.get("target_ou")
    if target and str(target).lower() not in seen_ous:
        err("domain_join.target_ou", f"'{target}' is not in organizational_units")

    # ── Resource profiles ────────────────────────────────────────────────────
    profiles = cfg.get("resource_profiles") or {}
    active = cfg.get("resource_profile") or "standard"
    if not isinstance(profiles, dict):
        err("resource_profiles", "must be an object: a profile name for each set of memory sizes")
        profiles = {}
    names = ["standard"] + [n for n in profiles if n != "standard" and not str(n).startswith("_")]
    if active not in names:
        err("resource_profile", f"'{active}' is not a profile (choose from: {', '.join(names)})")
    for pname in names:
        prof = profiles.get(pname) or {}
        where = f"resource_profiles.{pname}"
        if not isinstance(prof, dict):
            err(where, "must be an object with ram_gb and ram_headroom_gb")
            continue
        sizes = prof.get("ram_gb") or {}
        if not isinstance(sizes, dict):
            err(f"{where}.ram_gb", "must map a role to a number of GB, e.g. {\"domain_controller\": 2}")
            sizes = {}
        for role, gb in sizes.items():
            if role not in KNOWN_ROLES:
                err(f"{where}.ram_gb", f"'{role}' is not a role (choose from {', '.join(KNOWN_ROLES)})")
            elif not isinstance(gb, int) or isinstance(gb, bool):
                err(f"{where}.ram_gb.{role}", f"'{gb}' must be a whole number of GB")
            elif gb < MIN_RAM_GB[role]:
                err(f"{where}.ram_gb.{role}", f"{gb} GB is below the {MIN_RAM_GB[role]} GB that {MIN_RAM_WHY[role]} needs")
            elif role not in by_role:
                warn(f"{where}.ram_gb.{role}", f"no VM has the role '{role}', so this size is never used")
        reserve = prof.get("ram_headroom_gb")
        if reserve is not None:
            if not isinstance(reserve, int) or isinstance(reserve, bool) or reserve < 0:
                err(f"{where}.ram_headroom_gb", "must be a whole number of GB (0 or more)")
            elif reserve < 2:
                warn(f"{where}.ram_headroom_gb", f"{reserve} GB left for the host is very little; the host itself will start paging")

    # ── Remote Desktop ───────────────────────────────────────────────────────
    rd = cfg.get("remote_desktop") or {}
    if not isinstance(rd, dict):
        err("remote_desktop", "must be an object: {\"enable\": true, \"roles\": [\"domain_controller\", \"workstation\"]}")
        rd = {}
    if "enable" in rd and not isinstance(rd["enable"], bool):
        err("remote_desktop.enable", "must be true or false")
    rd_roles = rd.get("roles", ["domain_controller", "workstation"])
    if not isinstance(rd_roles, list):
        err("remote_desktop.roles", "must be a list of roles, e.g. [\"domain_controller\", \"workstation\"]")
        rd_roles = []
    for j, role in enumerate(rd_roles):
        if role == "router":
            err(f"remote_desktop.roles[{j}]", "the router is the lab's only door to the outside (its Uplink NIC is on the Default "
                                              "Switch); Remote Desktop is never turned on there")
        elif role not in ("domain_controller", "workstation"):
            err(f"remote_desktop.roles[{j}]", f"'{role}' is not a role Remote Desktop is set up on (choose domain_controller and/or workstation)")
        elif role not in by_role:
            warn(f"remote_desktop.roles[{j}]", f"no VM has the role '{role}', so there is nothing to turn it on for")
    if rd.get("enable") is True and not rd_roles:
        warn("remote_desktop.roles", "Remote Desktop is enabled for no machine")

    # ── Security baseline ────────────────────────────────────────────────────
    sbl = cfg.get("security_baseline") or {}
    if not isinstance(sbl, dict):
        err("security_baseline", "must be an object: {\"enabled\": true, \"skip\": []}")
        sbl = {}
    if "enabled" in sbl and not isinstance(sbl["enabled"], bool):
        err("security_baseline.enabled", "must be true or false")
    skip = sbl.get("skip") or []
    if not isinstance(skip, list):
        err("security_baseline.skip", "must be a list of setting ids, e.g. [\"smb-signing\"]")
        skip = []
    from infrastructure import security_baseline
    known = security_baseline.ids()
    for j, sid in enumerate(skip):
        if sid not in known:
            err(f"security_baseline.skip[{j}]", f"'{sid}' is not a baseline setting (see 'python main.py baseline'; ids: {', '.join(known)})")
    if sbl.get("enabled") and skip and not [s for s in known if s not in skip]:
        warn("security_baseline.skip", "every setting is skipped, so the baseline does nothing; set enabled to false instead")

    # ── Golden images ────────────────────────────────────────────────────────
    gi = cfg.get("golden_images") or {}
    if gi and not isinstance(gi.get("enabled", False), bool):
        err("golden_images.enabled", "must be true or false")
    if gi.get("enabled") and not _LAB_ID.match(str(lab_id)):
        err("golden_images", "golden images need a short lab_id (see hyperv.lab_id)")
    images = gi.get("images")
    if images is not None:
        if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
            err("golden_images.images", f"must be a list of image names (choose from: {', '.join(GOLDEN_IMAGE_KEYS)})")
        else:
            for n, image in enumerate(images):
                if image not in GOLDEN_IMAGE_KEYS:
                    err(f"golden_images.images[{n}]", f"'{image}' is not a golden image (choose from: {', '.join(GOLDEN_IMAGE_KEYS)})")
            if gi.get("enabled") and not images:
                warn("golden_images.images", "no image is listed, so golden images change nothing; set enabled to false instead")

    # ── Install media ────────────────────────────────────────────────────────
    media = cfg.get("install_media") or {}
    for key in ("server_iso", "windows_iso"):
        if media.get(key) and not str(media[key]).lower().endswith(".iso"):
            warn(f"install_media.{key}", f"'{media[key]}' does not end in .iso")

    return issues


def summarize(issues: list[Issue]) -> tuple[int, int]:
    return (sum(i.level == "ERROR" for i in issues), sum(i.level == "WARN" for i in issues))


def print_report(issues: list[Issue]) -> bool:
    """Print the findings; True when there is no ERROR."""
    errors, warnings = summarize(issues)
    print()
    for i in sorted(issues, key=lambda i: (i.level != "ERROR", i.where)):
        print(f"  [{i.level:<5}] {i.where}: {i.message}")
    if not issues:
        print("  The configuration looks consistent.")
    print(f"\n  {errors} error(s), {warnings} warning(s)\n")
    return errors == 0
