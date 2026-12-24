"""
core/verify.py - prove that a built lab is what the config says it should be.

`python main.py verify` runs read-only probes inside the running lab VMs and compares
what they report with expectations DERIVED FROM THE CONFIG (nothing here hard-codes
"ACME" values), so a lab that was built correctly passes and a lab that drifted, broke
or was only half built fails with a specific line saying what is wrong.

Shape: each area has one PowerShell probe (prints `key=value` / `row|a|b` lines) and one
pure evaluator (output text + Expectations -> [Result]).  The evaluators are unit-tested
offline against canned output; only `run_verify` touches a VM.  Nothing is changed in the
lab, and a VM that is not running is reported, never started.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

import config_loader as cl
from domain.dn import domain_dn, ou_dn
from infrastructure import remote_desktop as rdp
from infrastructure import security_baseline as sb
from infrastructure.gpo_manager import GPO_NAME
from infrastructure.shares import _to_local_home_path
from utils.logger import get_logger
from utils.powershell_runner import ps_array, ps_quote
from utils.ps_scripts import render

log = get_logger("verify")


# ── Results ──────────────────────────────────────────────────────────────────

@dataclass
class Result:
    group: str
    name: str
    status: str            # PASS | FAIL | WARN | SKIP   (only FAIL makes `verify` exit 1)
    detail: str = ""


def _check(group: str, name: str, ok: bool, good: str = "", bad: str = "") -> Result:
    return Result(group, name, "PASS" if ok else "FAIL", good if ok else bad)


def _advise(group: str, name: str, ok: bool, good: str = "", bad: str = "") -> Result:
    """Like _check, but a miss is a WARN: worth fixing, not a broken lab."""
    return Result(group, name, "PASS" if ok else "WARN", good if ok else bad)


# ── Parsing guest output ─────────────────────────────────────────────────────

_KV = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_kv(text: str) -> dict:
    """`key=value` lines -> dict (last one wins).  Row lines (`a|b|c`) never match."""
    out = {}
    for line in (text or "").splitlines():
        m = _KV.match(line.strip())
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def parse_rows(text: str, kind: str) -> list:
    """`kind|a|b|c` lines -> [[a, b, c], ...]."""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith(kind + "|"):
            rows.append(line.split("|")[1:])
    return rows


def _truthy(v) -> bool:
    return str(v).strip().lower() == "true"


# ── Expectations (from the config) ───────────────────────────────────────────

@dataclass
class Expectations:
    domain: str
    netbios: str
    domain_dn: str
    gateway: str
    dns_primary: str
    router_vm: str
    dc_vm: str
    ws_vm: str
    router_ip: str
    dc_ip: str
    policy: dict
    ou_dns: list
    users: list                    # [(sam, enabled, ou_dn)]
    shares: list                   # [(name, path)]
    home_paths: list               # local paths on the DC
    scope: dict
    reservation_ip: str
    reverse_zone: str
    dns_records: dict              # host -> ip
    gpo_name: str
    gpo_values: dict               # ValueName -> expected string
    ws_ou_dn: str
    extra: dict = field(default_factory=dict)
    vms: list = field(default_factory=list)        # [{name, role, cpu, ram_gb}] for the router, DC and workstation
    lab_switch: str = ""
    uplink_id: str = ""                            # GUID of the Default Switch the router's Uplink NIC attaches to
    baseline: dict = field(default_factory=lambda: {"enabled": False})   # the security baseline (infrastructure/security_baseline.py)
    rdp: dict = field(default_factory=lambda: {"enabled": False, "vms": []})   # Remote Desktop (infrastructure/remote_desktop.py)

    @staticmethod
    def from_config() -> "Expectations":
        dom = cl.get_domain_config()
        net = cl.get_network_config()
        domain = dom["name"]
        base = domain_dn(domain)
        dhcp = cl.get_dhcp_config()
        gpo = cl.get_gpo_config()
        sec = gpo.get("domain_security", {})
        pw, lo = sec.get("password_policy", {}), sec.get("account_lockout", {})
        logon = gpo.get("interactive_logon", {})
        router, dc, ws = cl.get_router_name(), cl.get_dc_name(), cl.get_workstation_name()
        router_ip = cl.get_vm_by_role("router").get("ip", net.get("gateway", "192.168.4.1"))
        dc_ip = cl.get_vm_by_role("domain_controller").get("ip", net.get("dns_primary", "192.168.4.3"))
        network_id = ".".join(dhcp.get("start_ip", "192.168.4.100").split(".")[:3])
        join = cl.get_domain_join()
        return Expectations(
            domain=domain, netbios=dom["netbios"], domain_dn=base,
            gateway=net.get("gateway", "192.168.4.1"), dns_primary=net.get("dns_primary", "192.168.4.3"),
            router_vm=router, dc_vm=dc, ws_vm=ws, router_ip=router_ip, dc_ip=dc_ip,
            policy={
                "minlen": int(pw.get("minimum_length", 10)),
                "maxage_days": int(pw.get("maximum_age_days", 180)),
                "lockout_threshold": int(lo.get("threshold", 10)),
                "lockout_duration_min": int(lo.get("duration_minutes", 40)),
                "lockout_window_min": int(lo.get("reset_minutes", 30)),
            },
            ou_dns=[ou_dn(p, base) for p in cl.get_ous()],
            users=[(u["username"], not u.get("disabled", False), ou_dn(u.get("ou", ""), base)) for u in cl.get_users()],
            shares=[(s["name"], s["path"]) for s in cl.get_shares()],
            home_paths=[_to_local_home_path(h["path"]) for h in cl.get_home_directories()],
            scope={
                "name": dhcp.get("scope_name", "AcmeBusiness"),
                "start": dhcp.get("start_ip", "192.168.4.100"), "end": dhcp.get("end_ip", "192.168.4.200"),
                "router": dhcp.get("router", "192.168.4.1"), "dns": dhcp.get("dns_server", "192.168.4.3"),
                "dns_domain": dhcp.get("dns_domain", domain),
            },
            reservation_ip=dhcp.get("start_ip", "192.168.4.100"),
            reverse_zone=".".join(reversed(network_id.split("."))) + ".in-addr.arpa",
            dns_records={router: router_ip, dc: dc_ip},
            gpo_name=GPO_NAME,
            gpo_values={
                "LegalNoticeCaption": str(logon.get("banner_title", "")),
                "LegalNoticeText": str(logon.get("banner_message", "")),
                "DontDisplayLastUserName": "1" if logon.get("hide_last_user", True) else "0",
                "InactivityTimeoutSecs": str(gpo.get("inactivity_timeout_seconds", 600)),
            },
            ws_ou_dn=ou_dn(join.get("target_ou", "CorporateOffice/Computers"), base),
            vms=[{"name": v["name"], "role": v["role"], "cpu": int(v.get("cpu", 1)), "ram_gb": int(v.get("ram_gb", 2))}
                 for v in (cl.get_vm_by_role("router"), cl.get_vm_by_role("domain_controller"), cl.get_vm_by_role("workstation"))
                 if v],
            lab_switch=cl.get_internal_switch(), uplink_id=cl.get_uplink_switch_id().lower(),
            baseline=_baseline_expectations(),
            rdp={"enabled": rdp.enabled(), "vms": rdp.targets() if rdp.enabled() else []},
        )


def _baseline_expectations() -> dict:
    """What the security baseline should have left behind, from the same plan that built it."""
    if not sb.enabled():
        return {"enabled": False}
    return {"enabled": True, "gpos": sb.plan(),
            "dc_rows": sb.effective_rows(True), "ws_rows": sb.effective_rows(False),
            "dc_audit": sb.audit_rows(True), "ws_audit": sb.audit_rows(False)}


# ── Probes (PowerShell run inside a guest; read-only) ───────────────────────────────────
# The scripts live in scripts/probes/*.ps1 (see utils/ps_scripts.py); a test asserts
# that nothing under scripts/probes/ contains a state-changing cmdlet.

def build_probes(exp: Expectations) -> dict:
    """The exact scripts run on each VM, rendered from the expectations."""
    probes = _core_probes(exp)
    if exp.rdp["vms"]:
        probes["rdp"] = render("probes/rdp")
    if exp.baseline["enabled"]:
        b = exp.baseline
        probes["dc_baseline"] = render(
            "probes/dc_baseline", gpos=ps_array(f"{g['name']}|{g['target']}" for g in b["gpos"]),
            rows=ps_array(f"{g['name']}|{k}|{v}" for g in b["gpos"] for k, v, _t, _d in g["rows"]))
        for key, rows, audit in (("dc_effective", b["dc_rows"], b["dc_audit"]), ("ws_effective", b["ws_rows"], b["ws_audit"])):
            probes[key] = render("probes/baseline_effective", rows=ps_array(f"{k}|{v}" for k, v, _t, _d in rows),
                                 audit=ps_array(a.guid for a in audit))
    return probes


def _core_probes(exp: Expectations) -> dict:
    return {
        "router": render("probes/router"),
        "dc_core": render("probes/dc_core"),
        "dc_directory": render(
            "probes/dc_directory",
            users=ps_array(u[0] for u in exp.users), computers=ps_array([exp.ws_vm])),
        "dc_services": render(
            "probes/dc_services",
            zones=ps_array([exp.domain, exp.reverse_zone]),
            record_hosts=ps_array(exp.dns_records), domain=ps_quote(exp.domain),
            scope_name=ps_quote(exp.scope["name"]), dc_ip=ps_quote(exp.dc_ip),
            shares=ps_array(n for n, _ in exp.shares), homes=ps_array(exp.home_paths),
            gpo=ps_quote(exp.gpo_name), domain_dn=ps_quote(exp.domain_dn)),
        "workstation": render("probes/workstation", gpo_re=ps_quote(re.escape(exp.gpo_name))),
    }


# ── Evaluators (pure: probe output + expectations -> results) ────────────────

def eval_router(text: str, exp: Expectations) -> list:
    kv = parse_kv(text)
    g = "router"
    up = kv.get("uplink_ip", "")
    return [
        _check(g, "Routing and Remote Access service running", kv.get("remoteaccess") == "Running",
               "RemoteAccess is running", f"RemoteAccess is '{kv.get('remoteaccess')}'"),
        _check(g, "NAT configured on both interfaces", _truthy(kv.get("nat_uplink")) and _truthy(kv.get("nat_lab")),
               "Uplink (public) and Lab (private) are in the NAT configuration",
               f"nat_uplink={kv.get('nat_uplink')} nat_lab={kv.get('nat_lab')}"),
        _check(g, "Lab side is the gateway address", exp.gateway in kv.get("lab_ip", "").split(","),
               f"Lab = {kv.get('lab_ip')}", f"Lab has '{kv.get('lab_ip')}', expected {exp.gateway}"),
        _check(g, "Uplink holds a real DHCP lease", bool(up) and not up.startswith("169.254"),
               f"Uplink = {up}", f"Uplink is '{up}' (no lease from the Default Switch)"),
        _check(g, "Router reaches the internet", _truthy(kv.get("internet")),
               "1.1.1.1 answers", "1.1.1.1 does not answer from the router"),
    ]


def eval_dc_core(text: str, exp: Expectations) -> list:
    kv = parse_kv(text)
    g = "domain controller"
    out = []
    down = [s for s in ("NTDS", "DNS", "DHCPServer", "ADWS", "Netlogon", "KDC") if kv.get(f"svc_{s}") != "Running"]
    out.append(_check(g, "AD, DNS, DHCP, ADWS, Netlogon and KDC services running", not down,
                      "all six running", "not running: " + ", ".join(down)))
    out.append(_check(g, "Domain name", kv.get("domain", "").lower() == exp.domain.lower()
                      and kv.get("netbios", "").lower() == exp.netbios.lower(),
                      f"{kv.get('domain')} ({kv.get('netbios')})",
                      f"got '{kv.get('domain')}' / '{kv.get('netbios')}', expected {exp.domain} / {exp.netbios}"))
    out.append(_check(g, "Server is a domain controller", kv.get("role") in ("4", "5"),
                      f"domain role {kv.get('role')}", f"domain role is '{kv.get('role')}' (need 4 or 5)"))
    p = exp.policy
    got = {k: kv.get(k) for k in p}
    wrong = [f"{k}={got[k]} (want {v})" for k, v in p.items() if str(got[k]) != str(v)]
    out.append(_check(g, "Password and lockout policy match the config", not wrong,
                      ", ".join(f"{k}={v}" for k, v in p.items()), "; ".join(wrong)))
    out.append(_check(g, "Password complexity enforced", _truthy(kv.get("complexity")),
                      "complexity on", f"complexity is '{kv.get('complexity')}'"))
    return out


def eval_dc_directory(text: str, exp: Expectations) -> list:
    g = "directory"
    present = {r[0].lower() for r in parse_rows(text, "ou") if r}
    missing = [d for d in exp.ou_dns if d.lower() not in present]
    out = [_check(g, "Organizational units exist", not missing,
                  f"{len(exp.ou_dns)} configured OUs present", "missing: " + "; ".join(missing))]
    users = {r[0]: r[1:] for r in parse_rows(text, "user") if r}
    for sam, enabled, want_ou in exp.users:
        row = users.get(sam)
        if not row or row[0] == "MISSING":
            out.append(Result(g, f"User {sam}", "FAIL", "does not exist"))
            continue
        is_enabled, dn = _truthy(row[0]), (row[1] if len(row) > 1 else "")
        problems = []
        if is_enabled != enabled:
            problems.append(f"enabled={is_enabled}, expected {enabled}")
        if not dn.lower().endswith(("," + want_ou).lower()):
            problems.append(f"in '{dn}', expected under '{want_ou}'")
        out.append(_check(g, f"User {sam}", not problems,
                          f"{'enabled' if is_enabled else 'disabled'}, in the right OU", "; ".join(problems)))
    comps = {r[0]: r[1] for r in parse_rows(text, "computer") if len(r) > 1}
    dn = comps.get(exp.ws_vm, "MISSING")
    out.append(_check(g, f"Computer account {exp.ws_vm} is in the right OU",
                      dn != "MISSING" and dn.lower().endswith(("," + exp.ws_ou_dn).lower()),
                      dn, f"'{dn}', expected under '{exp.ws_ou_dn}'"))
    return out


def eval_dc_services(text: str, exp: Expectations) -> list:
    kv = parse_kv(text)
    out = []
    g = "dns"
    zones = {r[0].lower(): _truthy(r[1]) for r in parse_rows(text, "zone") if len(r) > 1}
    for z in (exp.domain, exp.reverse_zone):
        out.append(_check(g, f"Zone {z}", zones.get(z.lower(), False), "exists", "missing"))
    recs = {r[0].lower(): r[1] for r in parse_rows(text, "rec") if len(r) > 1}
    for host, ip in exp.dns_records.items():
        got = recs.get(host.lower(), "")
        out.append(_check(g, f"A record {host}", ip in got.split(","), f"{host} -> {got}", f"'{got}', expected {ip}"))
    out.append(_check(g, "DNS forwarders configured", bool(kv.get("forwarders")),
                      kv.get("forwarders", ""), "no forwarders (lab DNS cannot resolve the internet)"))

    g = "dhcp"
    s = exp.scope
    scope_rows = [r for r in parse_rows(text, "scope") if r]
    row = scope_rows[0] if scope_rows else ["MISSING"]
    if row[0] == "MISSING" or len(row) < 4:
        out.append(Result(g, f"Scope {s['name']}", "FAIL", "does not exist"))
    else:
        ok = row[1] == s["start"] and row[2] == s["end"] and row[3].lower() == "active"
        out.append(_check(g, f"Scope {s['name']}", ok, f"{row[1]}-{row[2]} {row[3]}",
                          f"{row[1]}-{row[2]} {row[3]}, expected {s['start']}-{s['end']} Active"))
    out.append(_check(g, "Server authorized in Active Directory", _truthy(kv.get("dhcp_authorized")),
                      "authorized", "not authorized (it would hand out no leases)"))
    out.append(_check(g, "Server is actually serving (passed its last authorization check)", _truthy(kv.get("dhcp_servicing")),
                      "serving", "stopped servicing: it started before Active Directory was up and gave up; "
                                 "restart it with Restart-Service DHCPServer ('python main.py start' does this for you)"))
    out.append(_check(g, "Scope options: router, DNS server, DNS domain",
                      kv.get("opt3") == s["router"] and kv.get("opt6") == s["dns"]
                      and kv.get("opt15", "").lower() == s["dns_domain"].lower(),
                      f"router {kv.get('opt3')}, dns {kv.get('opt6')}, domain {kv.get('opt15')}",
                      f"router={kv.get('opt3')} dns={kv.get('opt6')} domain={kv.get('opt15')}; "
                      f"expected {s['router']} / {s['dns']} / {s['dns_domain']}"))
    res = {r[0]: r[1:] for r in parse_rows(text, "reservation") if r}
    out.append(_check(g, f"Reservation at {exp.reservation_ip}", exp.reservation_ip in res,
                      f"{exp.reservation_ip} -> {'|'.join(res.get(exp.reservation_ip, []))}",
                      "no reservation for the workstation"))

    g = "file services"
    for name, path in exp.shares:
        row = next((r for r in parse_rows(text, "share") if r and r[0] == name), None)
        ok = bool(row) and len(row) > 2 and row[1].lower() == path.lower() and _truthy(row[2])
        out.append(_check(g, f"Share {name}", ok, f"{name} -> {path}",
                          "missing" if not row else f"path '{row[1] if len(row) > 1 else ''}' exists={row[2] if len(row) > 2 else ''}, expected {path}"))
    for p in exp.home_paths:
        row = next((r for r in parse_rows(text, "home") if r and r[0].lower() == p.lower()), None)
        out.append(_check(g, f"Home folder {p}", bool(row) and len(row) > 1 and _truthy(row[1]), "exists", "missing"))
    out.append(_check(g, "Data volume E: is fixed NTFS", kv.get("data_volume") == "Fixed/NTFS",
                      "Fixed/NTFS", f"'{kv.get('data_volume')}'"))

    g = "group policy"
    out.append(_check(g, f"GPO '{exp.gpo_name}' exists", _truthy(kv.get("gpo_exists")), "exists", "missing"))
    out.append(_check(g, "GPO linked to the domain root", _truthy(kv.get("gpo_linked")), "linked and enabled", "not linked"))
    vals = {r[0]: "|".join(r[1:]) for r in parse_rows(text, "gpoval") if r}
    wrong = [f"{k}='{vals.get(k)}' (want '{v}')" for k, v in exp.gpo_values.items() if vals.get(k) != v]
    out.append(_check(g, "GPO settings match the config", not wrong, f"{len(exp.gpo_values)} settings", "; ".join(wrong)))
    return out


def _shown(items: list, limit: int = 6) -> str:
    return "; ".join(items[:limit]) + (f" (+{len(items) - limit} more)" if len(items) > limit else "")


def eval_dc_baseline(text: str, exp: Expectations) -> list:
    """The baseline GPOs: each exists, is linked and enabled, and holds every value the tool sets."""
    g = "security baseline"
    gpos = {r[0]: r[1:] for r in parse_rows(text, "bgpo") if r}
    vals = {(r[0], r[1], r[2]): "|".join(r[3:]) for r in parse_rows(text, "bval") if len(r) >= 4}
    out = []
    for gp in exp.baseline["gpos"]:
        exists, linked = (gpos.get(gp["name"], []) + ["False", "False"])[:2]
        out.append(_check(g, f"GPO '{gp['name']}' exists and is linked to {gp['target']}",
                          _truthy(exists) and _truthy(linked), "exists, linked and enabled",
                          "missing (run 'python main.py baseline apply')" if not _truthy(exists) else "exists but is not linked and enabled"))
        wrong = [f"{v}='{vals.get((gp['name'], k, v), 'MISSING')}' (want {d})" for k, v, _t, d in gp["rows"]
                 if vals.get((gp["name"], k, v), "MISSING") != str(d)]
        out.append(_check(g, f"GPO '{gp['name']}' holds its settings", not wrong,
                          f"{len(gp['rows'])} values in {len(gp['settings'])} settings", _shown(wrong)))
    return out


def _eval_effective(text: str, vm: str, rows: list, audit: list) -> list:
    g = "security baseline"
    eff = {(r[0], r[1]): "|".join(r[2:]) for r in parse_rows(text, "beff") if len(r) >= 3}
    wrong = [f"{v}='{eff.get((k, v), 'MISSING')}' (want {d})" for k, v, _t, d in rows if eff.get((k, v), "MISSING") != str(d)]
    out = [_check(g, f"Baseline values are in effect on {vm}", not wrong, f"{len(rows)} registry values",
                  _shown(wrong) + " - policy arrives at the next refresh; 'gpupdate /force' on the VM brings it now")]
    got = {r[0]: "|".join(r[1:]) for r in parse_rows(text, "baudit") if len(r) >= 2}
    bad = []
    for a in audit:
        want = " and ".join(n for n, on in (("Success", a.success), ("Failure", a.failure)) if on) or "No Auditing"
        if got.get(a.guid, "MISSING") != want:
            bad.append(f"{a.name}='{got.get(a.guid, 'MISSING')}' (want {want})")
    if audit:
        out.append(_check(g, f"Audit policy is set on {vm}", not bad, f"{len(audit)} subcategories", _shown(bad)))
    return out


def eval_dc_effective(text: str, exp: Expectations) -> list:
    return _eval_effective(text, exp.dc_vm, exp.baseline["dc_rows"], exp.baseline["dc_audit"])


def eval_ws_effective(text: str, exp: Expectations) -> list:
    return _eval_effective(text, exp.ws_vm, exp.baseline["ws_rows"], exp.baseline["ws_audit"])


def _eval_rdp(text: str, vm: str) -> list:
    kv = parse_kv(text)
    g = "remote desktop"
    reach = {"firewall rule enabled": _truthy(kv.get("rdp_firewall")), "service running": kv.get("rdp_service") == "Running",
             "listening on 3389": _truthy(kv.get("rdp_listening"))}
    missing = [k for k, ok in reach.items() if not ok]
    return [
        _check(g, f"Remote Desktop is on in {vm} and requires NLA", _truthy(kv.get("rdp_allowed")) and _truthy(kv.get("rdp_nla")),
               "connections allowed, Network Level Authentication required",
               f"allowed={kv.get('rdp_allowed')} nla={kv.get('rdp_nla')} (the build turns it on; remote_desktop.enable in the config)"),
        _check(g, f"Remote Desktop is reachable in {vm}", not missing, "firewall open, service running, listening on 3389",
               "missing: " + ", ".join(missing)),
    ]


def eval_dc_rdp(text: str, exp: Expectations) -> list:
    return _eval_rdp(text, exp.dc_vm)


def eval_ws_rdp(text: str, exp: Expectations) -> list:
    return _eval_rdp(text, exp.ws_vm)


def eval_workstation(text: str, exp: Expectations) -> list:
    kv = parse_kv(text)
    g = "workstation"
    s = exp.scope
    out = [
        _check(g, "Joined to the domain",
               _truthy(kv.get("joined")) and kv.get("domain", "").lower() == exp.domain.lower(),
               kv.get("domain", ""), f"joined={kv.get('joined')} domain='{kv.get('domain')}'"),
        _check(g, "Secure channel to the domain is healthy", _truthy(kv.get("secure_channel")), "ok", "broken"),
    ]
    ip = kv.get("ip", "")
    try:
        in_scope = ipaddress.ip_address(ip) >= ipaddress.ip_address(s["start"]) and \
                   ipaddress.ip_address(ip) <= ipaddress.ip_address(s["end"])
    except ValueError:
        in_scope = False
    out.append(_check(g, "Address came from the DHCP scope", in_scope and kv.get("dhcp") == "Enabled",
                      f"{ip} (DHCP)", f"ip='{ip}' dhcp='{kv.get('dhcp')}', expected a lease in {s['start']}-{s['end']}"))
    out.append(_check(g, "Gateway and DNS come from the lab",
                      kv.get("gateway") == exp.gateway and exp.dns_primary in kv.get("dns", "").split(","),
                      f"gw {kv.get('gateway')}, dns {kv.get('dns')}",
                      f"gw='{kv.get('gateway')}' dns='{kv.get('dns')}', expected {exp.gateway} / {exp.dns_primary}"))
    out.append(_check(g, "Name resolution works through the lab DNS", _truthy(kv.get("resolves")), "microsoft.com resolves", "cannot resolve"))
    out.append(_check(g, "Internet reachable THROUGH the router (NAT)",
                      _truthy(kv.get("tcp443")) and kv.get("first_hop") == exp.gateway,
                      f"tcp/443 ok via first hop {kv.get('first_hop')}",
                      f"tcp443={kv.get('tcp443')} first_hop='{kv.get('first_hop')}', expected via {exp.gateway}"))
    out.append(_check(g, f"'{exp.gpo_name}' applied", _truthy(kv.get("gpo_applied")), "applied", "not applied (try gpupdate /force)"))
    return out


def eval_host(text: str, exp: Expectations) -> list:
    """
    The Hyper-V side of the lab: hardware matches the config, and - the property the whole design
    rests on - the lab is isolated.  Every NIC is on the private lab switch, except the router's
    Uplink NIC on the Default Switch; nothing is on an External switch; no install media is left
    mounted (a VM that boots from it would reinstall itself).
    """
    g = "hyper-v host"
    vm_rows = {r[0]: r[1:] for r in parse_rows(text, "vm") if r}
    nics, dvds = {}, {}
    for r in parse_rows(text, "nic"):
        if len(r) >= 6:
            nics.setdefault(r[0], []).append(r[1:])
    for r in parse_rows(text, "dvd"):
        if len(r) >= 2:
            dvds.setdefault(r[0], []).append(r[1])
    out = []
    for want in exp.vms:
        name, role = want["name"], want["role"]
        row = vm_rows.get(name)
        if row is None:
            continue                                     # run_verify already reports a VM that does not exist
        state, gen, cpus, dyn, startup, maximum = (row + [""] * 6)[:6]
        mb = want["ram_gb"] * 1024
        only_memory = gen == "2" and str(cpus) == str(want["cpu"])
        fix = " (stop the lab and run 'python main.py resize' to apply the active resource profile)" if only_memory else ""
        out.append(_check(g, f"{name} hardware matches the config",
                          only_memory and str(startup) == str(mb),
                          f"generation 2, {cpus} vCPU, {mb} MB",
                          f"generation={gen} vCPU={cpus} startup={startup} MB; config says generation 2, {want['cpu']} vCPU, {mb} MB{fix}"))
        out.append(_advise(g, f"{name} memory is capped at the configured size",
                           _truthy(dyn) and str(maximum) == str(mb),
                           f"Dynamic Memory, at most {mb} MB",
                           f"maximum is {maximum} MB (the VM can grow past {mb} MB; a VM built before the cap existed - "
                           f"stop the lab and run 'python main.py resize' to cap it, or rebuild)"))
        want_uplink = role == "router"
        bad, lab_nics, uplink_nics = [], 0, 0
        for nic_name, sw_name, sw_id, sw_type, connected in nics.get(name, []):
            if sw_id == exp.uplink_id:
                uplink_nics += 1
                if not want_uplink:
                    bad.append(f"{nic_name} is on the uplink switch (only the router may be)")
            elif sw_name == exp.lab_switch:
                lab_nics += 1
                if sw_type != "Private":
                    bad.append(f"{nic_name} is on '{sw_name}' which is {sw_type}, not Private")
            else:
                bad.append(f"{nic_name} is on '{sw_name}' ({sw_type}): not the lab switch")
            if not _truthy(connected):
                bad.append(f"{nic_name} is not connected")
        if lab_nics != 1:
            bad.append(f"{lab_nics} NICs on the lab switch (expected 1)")
        if uplink_nics != (1 if want_uplink else 0):
            bad.append(f"{uplink_nics} NICs on the uplink (expected {1 if want_uplink else 0})")
        out.append(_check(g, f"{name} network isolation", not bad,
                          "lab switch (Private)" + (" + uplink NIC" if want_uplink else " only"), "; ".join(bad)))
        out.append(_check(g, f"{name} has no install media mounted", not dvds.get(name),
                          "no media", "mounted: " + ", ".join(dvds.get(name, [])) +
                          " (a restart could boot back into Setup; eject it)"))
    return out


# ── Runner ───────────────────────────────────────────────────────────────────

def _host_results(exp: Expectations) -> list:
    from utils.powershell_runner import run_ps
    names = [v["name"] for v in exp.vms]
    try:
        text = run_ps(render("host/verify_vms", vm_names=ps_array(names)), return_output=True, quiet=True, timeout=120) or ""
    except Exception as e:
        return [Result("hyper-v host", "read the VMs' hardware and network", "FAIL",
                       f"could not run: {(str(e).strip().splitlines() or [repr(e)])[-1][:200]}")]
    return eval_host(text, exp)


def _run_probe(vm: str, script: str, evaluator, exp: Expectations, group: str, timeout: int = 300) -> list:
    from core.hyperv_manager import exec_in_vm
    try:
        text = exec_in_vm(vm, script, return_output=True, timeout=timeout, quiet=True) or ""
    except Exception as e:
        last = (str(e).strip().splitlines() or [repr(e)])[-1][:200]
        return [Result(group, f"probe on {vm}", "FAIL", f"could not run: {last}")]
    return evaluator(text, exp)


def _license_results(vm_names) -> list:
    from core.hyperv_manager import license_state
    out = []
    for vm in vm_names:
        try:
            s = license_state(vm)
        except Exception as e:
            out.append(Result("licenses", vm, "FAIL", f"could not read: {(str(e).strip().splitlines() or [''])[-1][:120]}"))
            continue
        days = (s["grace_minutes"] or 0) // 1440
        if not s["ok"] and s.get("in_grace"):
            out.append(Result("licenses", f"{vm} Windows license", "WARN",
                              f"not activated yet: {days} day(s) of grace left; an evaluation activates itself once "
                              "it can reach the internet through the router"))
            continue
        out.append(_check("licenses", f"{vm} Windows license", s["ok"],
                          f"{s['name']}, {days} day(s) left" if days else s["name"],
                          f"NOT in good standing (status {s['status']}). A fresh Windows 11 evaluation reads like this until it has "
                          f"activated online: run 'python main.py activate'. A really expired evaluation shuts the VM down hourly"))
    return out


def run_verify(exp: Expectations | None = None) -> list:
    """Probe every lab VM that is running and return the results.  Changes nothing."""
    from core.hyperv_manager import vm_record
    exp = exp or Expectations.from_config()
    probes = build_probes(exp)
    results, running = [], {}

    for vm in (exp.router_vm, exp.dc_vm, exp.ws_vm):
        rec = vm_record(vm)
        if not rec:
            results.append(Result("vms", f"{vm} exists", "FAIL", "no such VM (run 'python main.py build')"))
        elif not rec.get("Owned"):
            results.append(Result("vms", f"{vm} owned by this lab", "FAIL", "exists but is not tagged as ours; not touching it"))
        elif rec.get("State") != "Running":
            results.append(Result("vms", f"{vm} running", "FAIL", f"state is {rec.get('State')} (start it; verify never starts VMs)"))
        else:
            running[vm] = True
            results.append(Result("vms", f"{vm} running", "PASS", "Running"))

    results += _host_results(exp)                         # hardware and isolation: true whether or not the VMs run

    def need(vm, group):
        if vm in running:
            return True
        results.append(Result(group, f"checks on {vm}", "SKIP", "VM is not running"))
        return False

    if need(exp.router_vm, "router"):
        results += _run_probe(exp.router_vm, probes["router"], eval_router, exp, "router")
    if need(exp.dc_vm, "domain controller"):
        results += _run_probe(exp.dc_vm, probes["dc_core"], eval_dc_core, exp, "domain controller")
        results += _run_probe(exp.dc_vm, probes["dc_directory"], eval_dc_directory, exp, "directory")
        results += _run_probe(exp.dc_vm, probes["dc_services"], eval_dc_services, exp, "services")
        if exp.dc_vm in exp.rdp["vms"]:
            results += _run_probe(exp.dc_vm, probes["rdp"], eval_dc_rdp, exp, "remote desktop")
        if "dc_baseline" in probes:
            results += _run_probe(exp.dc_vm, probes["dc_baseline"], eval_dc_baseline, exp, "security baseline")
            results += _run_probe(exp.dc_vm, probes["dc_effective"], eval_dc_effective, exp, "security baseline")
    if need(exp.ws_vm, "workstation"):
        results += _run_probe(exp.ws_vm, probes["workstation"], eval_workstation, exp, "workstation")
        if exp.ws_vm in exp.rdp["vms"]:
            results += _run_probe(exp.ws_vm, probes["rdp"], eval_ws_rdp, exp, "remote desktop")
        if "ws_effective" in probes:
            results += _run_probe(exp.ws_vm, probes["ws_effective"], eval_ws_effective, exp, "security baseline")
    results += _license_results(list(running))
    return results


def print_report(results: list) -> bool:
    """Print a grouped report; True when nothing failed."""
    group = None
    print()
    for r in results:
        if r.group != group:
            group = r.group
            print(f"  -- {group}")
        print(f"    [{r.status}] {r.name}" + (f"  -  {r.detail}" if r.detail else ""))
    fails = sum(r.status == "FAIL" for r in results)
    skips = sum(r.status == "SKIP" for r in results)
    warns = sum(r.status == "WARN" for r in results)
    print(f"\n  {len(results)} checks: {len(results) - fails - skips - warns} passed, {fails} failed, "
          f"{warns} warning(s), {skips} skipped\n")
    return fails == 0
