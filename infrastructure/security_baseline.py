"""
infrastructure/security_baseline.py - a security baseline for the lab's domain, as Group Policy.

What it builds (after the base policy, in the build's "Security Baseline" phase):

    "<NETBIOS> Security Baseline - Computers"          linked to the domain root: every domain computer
    "<NETBIOS> Security Baseline - Domain Controllers" linked to the Domain Controllers OU

Each GPO holds registry-backed policy values, set with Set-GPRegistryValue: the same mechanism that
already delivers the logon banner.  On top of that, the advanced AUDIT policy is set on each domain
computer by subcategory GUID with auditpol (a GPO can only carry audit policy as a file in SYSVOL,
which is far easier to get subtly wrong than a registry value; the local setting is read back by
`verify`).  Everything it does is listed in CATALOG below, with the reason a class should care, and
`python main.py baseline` prints that list.

The catalog is DATA and the planning is pure, so what gets applied, what `verify` expects and what
the documentation says all come from one table.  A setting that does not suit an exercise (SMB signing
off, to demonstrate relaying) is turned off with its id in "security_baseline": {"skip": [...]}.

Deliberately NOT here: renaming the built-in Administrator (this tool signs in as it), LSA protection
(it blocks the credential-theft tools a security class wants to demonstrate), and anything that closes
a port a lab role needs.

STATUS: written and unit-tested, NOT yet run on real VMs, so it ships OFF ("security_baseline": {"enabled":
false}).  Turn it on, build (or `baseline apply` on a running lab) and `verify`; once that passes the plan
is to ship it ON.  `enabled()` is the single switch: the build phase, `baseline apply` and `verify` all
follow it.
"""
from __future__ import annotations

from dataclasses import dataclass

import config_loader as cl
from domain.dn import domain_dn
from utils.logger import get_logger
from utils.powershell_runner import ps_array, ps_quote
from utils.ps_scripts import render

log = get_logger("security_baseline")

COMPUTERS, DOMAIN_CONTROLLERS = "computers", "domain_controllers"
AUDIT_ID = "audit-policy"                       # one id for the whole audit-policy set (it is not a GPO value)
DWORD, STRING = "DWord", "String"


@dataclass(frozen=True)
class Setting:
    id: str            # stable; what the config's "skip" list names
    gpo: str           # COMPUTERS or DOMAIN_CONTROLLERS
    group: str
    title: str
    why: str           # one sentence a student can be asked about
    items: tuple       # ((registry key, value name, type, data), ...)


_LSA = r"HKLM\SYSTEM\CurrentControlSet\Control\Lsa"
_SRV = r"HKLM\SYSTEM\CurrentControlSet\Services\LanmanServer\Parameters"
_WKS = r"HKLM\SYSTEM\CurrentControlSet\Services\LanmanWorkstation\Parameters"
_NETLOGON = r"HKLM\SYSTEM\CurrentControlSet\Services\Netlogon\Parameters"
_FIREWALL = r"HKLM\SOFTWARE\Policies\Microsoft\WindowsFirewall"
_PROFILES = ("DomainProfile", "PrivateProfile", "PublicProfile")

CATALOG: tuple = (
    # ── network ──────────────────────────────────────────────────────────────
    Setting("smb1-off", COMPUTERS, "network", "SMB version 1 is switched off (server and client)",
            "SMB1 is the protocol EternalBlue and WannaCry rode in on; nothing in a current lab needs it.",
            ((_SRV, "SMB1", DWORD, 0), (r"HKLM\SYSTEM\CurrentControlSet\Services\mrxsmb10", "Start", DWORD, 4))),
    Setting("smb-signing", COMPUTERS, "network", "SMB signing is required (server and client)",
            "Signed SMB cannot be relayed or altered in transit, which defeats NTLM relay attacks on file shares.",
            ((_SRV, "RequireSecuritySignature", DWORD, 1), (_WKS, "RequireSecuritySignature", DWORD, 1))),
    Setting("smb-no-guest", COMPUTERS, "network", "SMB clients refuse insecure guest logons",
            "A share that lets 'guest' in without a password is how a fake file server harvests or plants files.",
            ((r"HKLM\SOFTWARE\Policies\Microsoft\Windows\LanmanWorkstation", "AllowInsecureGuestAuth", DWORD, 0),)),
    Setting("llmnr-mdns-off", COMPUTERS, "network", "LLMNR and mDNS name lookups are off",
            "Broadcast name lookups answer to anyone on the wire; tools like Responder use them to capture NTLM hashes.",
            ((r"HKLM\SOFTWARE\Policies\Microsoft\Windows NT\DNSClient", "EnableMulticast", DWORD, 0),
             (r"HKLM\SYSTEM\CurrentControlSet\Services\Dnscache\Parameters", "EnableMDNS", DWORD, 0))),
    Setting("firewall-on", COMPUTERS, "network", "Windows Firewall is on in every profile and blocks inbound by default",
            "A host firewall that a local admin cannot quietly turn off is the cheapest control there is.",
            tuple(item for p in _PROFILES for item in ((f"{_FIREWALL}\\{p}", "EnableFirewall", DWORD, 1),
                                                       (f"{_FIREWALL}\\{p}", "DefaultInboundAction", DWORD, 1)))),
    Setting("firewall-logging", COMPUTERS, "network", "The firewall logs dropped packets (16 MB)",
            "You cannot investigate what was never recorded: the log shows what was probed and blocked.",
            tuple(item for p in _PROFILES for item in ((f"{_FIREWALL}\\{p}\\Logging", "LogDroppedPackets", DWORD, 1),
                                                       (f"{_FIREWALL}\\{p}\\Logging", "LogFileSize", DWORD, 16384)))),
    Setting("rdp-nla", COMPUTERS, "network", "Remote Desktop needs Network Level Authentication and high encryption",
            "NLA makes a user authenticate before a session is built, which blunts brute force and BlueKeep-style bugs.",
            ((r"HKLM\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services", "UserAuthentication", DWORD, 1),
             (r"HKLM\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services", "MinEncryptionLevel", DWORD, 3))),
    # ── authentication ───────────────────────────────────────────────────────
    Setting("ntlmv2-only", COMPUTERS, "authentication", "NTLMv2 only (LAN Manager level 5)",
            "LM and NTLMv1 responses can be cracked in minutes; level 5 refuses to send or accept them.",
            ((_LSA, "LmCompatibilityLevel", DWORD, 5),)),
    Setting("no-lm-hash", COMPUTERS, "authentication", "LM password hashes are never stored",
            "The LM hash splits a password in two 7-character halves; storing it makes a stolen database trivial to crack.",
            ((_LSA, "NoLMHash", DWORD, 1),)),
    Setting("wdigest-off", COMPUTERS, "authentication", "WDigest does not keep plain-text passwords in memory",
            "With WDigest on, a memory dump of lsass.exe contains the password itself (the classic mimikatz demo).",
            ((r"HKLM\SYSTEM\CurrentControlSet\Control\SecurityProviders\WDigest", "UseLogonCredential", DWORD, 0),)),
    Setting("anonymous-restricted", COMPUTERS, "authentication", "Anonymous users cannot list accounts and shares",
            "An unauthenticated visitor should not be able to ask a server for its user list.",
            ((_LSA, "RestrictAnonymous", DWORD, 1), (_LSA, "RestrictAnonymousSAM", DWORD, 1))),
    Setting("secure-channel", COMPUTERS, "authentication", "The domain secure channel must be signed or sealed, with a strong key",
            "Members talk to their domain controller over this channel; it must not be downgraded.",
            ((_NETLOGON, "RequireSignOrSeal", DWORD, 1), (_NETLOGON, "RequireStrongKey", DWORD, 1))),
    Setting("ldap-signing", DOMAIN_CONTROLLERS, "authentication", "Domain controllers require LDAP signing",
            "Unsigned LDAP can be relayed to change the directory as someone else.",
            ((r"HKLM\SYSTEM\CurrentControlSet\Services\NTDS\Parameters", "LDAPServerIntegrity", DWORD, 2),)),
    Setting("zerologon-enforced", DOMAIN_CONTROLLERS, "authentication", "Zerologon protection is enforced (CVE-2020-1472)",
            "Without enforcement a machine on the network could take over the domain by resetting the DC's password.",
            ((_NETLOGON, "FullSecureChannelProtection", DWORD, 1),)),
    # ── endpoint ─────────────────────────────────────────────────────────────
    Setting("autorun-off", COMPUTERS, "endpoint", "AutoRun is off for every kind of drive",
            "A USB stick that starts running something when it is plugged in is a very old, still working trick.",
            ((r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\Explorer", "NoDriveTypeAutoRun", DWORD, 255),)),
    Setting("uac-admin-consent", COMPUTERS, "endpoint", "Administrators confirm elevation on the secure desktop",
            "A prompt that other software cannot click on its own is what makes UAC a barrier rather than a speed bump.",
            ((r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System", "ConsentPromptBehaviorAdmin", DWORD, 2),)),
    # ── logging ──────────────────────────────────────────────────────────────
    Setting("ps-script-block-logging", COMPUTERS, "logging", "PowerShell script blocks are logged",
            "Most attacks on Windows are PowerShell; this records what actually ran, even when it was obfuscated.",
            ((r"HKLM\SOFTWARE\Policies\Microsoft\Windows\PowerShell\ScriptBlockLogging", "EnableScriptBlockLogging", DWORD, 1),)),
    Setting("process-command-line", COMPUTERS, "logging", "Process-creation events include the command line",
            "'powershell.exe ran' is nearly useless; 'powershell.exe -enc ...' is evidence.",
            ((r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System\Audit", "ProcessCreationIncludeCmdLine_Enabled", DWORD, 1),)),
    Setting("security-log-size", COMPUTERS, "logging", "The Security event log holds 192 MB",
            "The default 20 MB log overwrites a busy server's evidence within hours.",
            ((r"HKLM\SOFTWARE\Policies\Microsoft\Windows\EventLog\Security", "MaxSize", DWORD, 196608),)),
    Setting("audit-subcategories", COMPUTERS, "logging", "Audit subcategory settings override the old category settings",
            "Without this the fine-grained audit policy below can be silently overridden by a legacy one.",
            ((_LSA, "SCENoApplyLegacyAuditPolicy", DWORD, 1),)),
)


# Advanced audit policy, set with auditpol on each domain computer.  GUIDs are Windows' own
# (`auditpol /list /subcategory:* /v`); they are used, not the names, so a localized OS works too.
@dataclass(frozen=True)
class Audit:
    guid: str
    name: str
    success: bool
    failure: bool
    dc_only: bool = False


_G = "{0CCE%s-69AE-11D9-BED3-505054503030}"
AUDIT: tuple = (
    Audit(_G % "923F", "Credential Validation", True, True),
    Audit(_G % "9242", "Kerberos Authentication Service", True, True, dc_only=True),
    Audit(_G % "9240", "Kerberos Service Ticket Operations", True, True, dc_only=True),
    Audit(_G % "9235", "User Account Management", True, True),
    Audit(_G % "9236", "Computer Account Management", True, False),
    Audit(_G % "9237", "Security Group Management", True, False),
    Audit(_G % "923B", "Directory Service Access", False, True, dc_only=True),
    Audit(_G % "923C", "Directory Service Changes", True, False, dc_only=True),
    Audit(_G % "9215", "Logon", True, True),
    Audit(_G % "9216", "Logoff", True, False),
    Audit(_G % "9217", "Account Lockout", False, True),
    Audit(_G % "921B", "Special Logon", True, False),
    Audit(_G % "922B", "Process Creation", True, False),
    Audit(_G % "922F", "Audit Policy Change", True, False),
    Audit(_G % "9230", "Authentication Policy Change", True, False),
    Audit(_G % "9228", "Sensitive Privilege Use", True, True),
    Audit(_G % "9210", "Security State Change", True, False),
)


# ── Plan (pure) ──────────────────────────────────────────────────────────────

def ids() -> list[str]:
    return [s.id for s in CATALOG] + [AUDIT_ID]


def config() -> dict:
    """{'enabled': bool, 'skip': [ids]}."""
    return cl.get_security_baseline_config()


def enabled() -> bool:
    return bool(config()["enabled"])


def active_settings(skip=None) -> list[Setting]:
    skip = set(config()["skip"] if skip is None else skip)
    return [s for s in CATALOG if s.id not in skip]


def audit_enabled(skip=None) -> bool:
    return AUDIT_ID not in set(config()["skip"] if skip is None else skip)


def gpo_names() -> dict:
    nb = cl.get_domain_config()["netbios"]
    return {COMPUTERS: f"{nb} Security Baseline - Computers",
            DOMAIN_CONTROLLERS: f"{nb} Security Baseline - Domain Controllers"}


def gpo_targets() -> dict:
    base = domain_dn(cl.get_domain_config()["name"])
    return {COMPUTERS: base, DOMAIN_CONTROLLERS: f"OU=Domain Controllers,{base}"}


def plan(skip=None) -> list[dict]:
    """
    The GPOs to create: [{'kind', 'name', 'target', 'settings': [Setting], 'rows': [(key, value, type, data)]}].
    A GPO with nothing left to set (everything skipped) is not planned.  Pure.
    """
    names, targets, out = gpo_names(), gpo_targets(), []
    for kind in (COMPUTERS, DOMAIN_CONTROLLERS):
        chosen = [s for s in active_settings(skip) if s.gpo == kind]
        if chosen:
            out.append({"kind": kind, "name": names[kind], "target": targets[kind], "settings": chosen,
                        "rows": [item for s in chosen for item in s.items]})
    return out


def audit_rows(is_dc: bool, skip=None) -> list[Audit]:
    """The audit subcategories to set on a domain controller (all) or a member computer (not the DC-only ones)."""
    if not audit_enabled(skip):
        return []
    return [a for a in AUDIT if is_dc or not a.dc_only]


def effective_rows(is_dc: bool, skip=None) -> list[tuple]:
    """(key, value name, type, data) that must be in effect on a domain controller (both GPOs) or a member (computers GPO only)."""
    return [item for g in plan(skip) if is_dc or g["kind"] == COMPUTERS for item in g["rows"]]


def setting_for(key: str, value: str) -> Setting | None:
    return next((s for s in CATALOG if any(i[0] == key and i[1] == value for i in s.items)), None)


# ── Scripts (rendered here so tests see exactly what a VM would run) ─────────

def gpo_script(g: dict) -> str:
    rows = [f"{k}|{v}|{t}|{d}" for k, v, t, d in g["rows"]]
    return render("guest/security_baseline_gpo", gpo=ps_quote(g["name"]), target=ps_quote(g["target"]),
                  comment=ps_quote("Security baseline written by hyperv-domain-lab-automation: " + ", ".join(s.id for s in g["settings"])),
                  rows=ps_array(rows))


def audit_script(rows: list[Audit]) -> str:
    return render("guest/audit_policy", rows=ps_array(f"{a.guid}|{str(a.success).lower()}|{str(a.failure).lower()}" for a in rows))


def parse_results(text: str) -> tuple[list, list]:
    """Guest output -> ([ok rows], [failed rows]); each row is the list after the first field.  Pure."""
    ok, bad = [], []
    for line in (text or "").splitlines():
        parts = line.strip().split("|")
        if parts[0] == "ok":
            ok.append(parts[1:])
        elif parts[0] == "failed":
            bad.append(parts[1:])
    return ok, bad


def explain_failures(failed: list) -> str:
    """Name the catalog settings behind failed registry rows, with the config line that skips them."""
    names = []
    for row in failed:
        s = setting_for(row[0], row[1]) if len(row) >= 2 else None
        label = f"{s.id} ({row[0]}\\{row[1]})" if s else "\\".join(row[:2])
        reason = row[2] if len(row) > 2 else ""
        names.append(f"{label}: {reason}")
    ids_ = sorted({setting_for(r[0], r[1]).id for r in failed if len(r) >= 2 and setting_for(r[0], r[1])})
    hint = f' Add {", ".join(repr(i) for i in ids_)} to "security_baseline": {{"skip": [...]}} to leave it out.' if ids_ else ""
    return "; ".join(names) + "." + hint


# ── Showing it (read-only, no host needed) ───────────────────────────────────

def describe() -> list[str]:
    """What the baseline sets, grouped by GPO and area, with the reason for each.  Pure."""
    names, targets = gpo_names(), gpo_targets()
    skip = set(config()["skip"])
    lines = [f"  The security baseline is {'ON' if enabled() else 'OFF'} (security_baseline.enabled in the config)."
             + (f" Skipped: {', '.join(sorted(skip))}." if skip else "")]
    if not enabled():
        lines.append("  It ships OFF until a live build has proven it. To try it, set \"security_baseline\": {\"enabled\": true},")
        lines.append("  then build, or run 'python main.py baseline apply' on a lab that is built and running.")
    for kind in (COMPUTERS, DOMAIN_CONTROLLERS):
        lines += ["", f"  GPO '{names[kind]}', linked to {targets[kind]}"]
        area = None
        for s in (s for s in CATALOG if s.gpo == kind):
            if s.group != area:
                area = s.group
                lines.append(f"    {area}")
            lines.append(f"      {'(skipped) ' if s.id in skip else ''}{s.id:<24} {s.title}")
            lines.append(f"      {'':<24} {s.why}")
    lines += ["", "  Advanced audit policy, set on each domain computer with auditpol"
              + (" (skipped)" if AUDIT_ID in skip else f" (id '{AUDIT_ID}')")]
    for a in AUDIT:
        what = " and ".join(n for n, on in (("success", a.success), ("failure", a.failure)) if on)
        lines.append(f"      {a.name:<36} {what}" + ("   (domain controller only)" if a.dc_only else ""))
    return lines


def show() -> int:
    print()
    for line in describe():
        print(line)
    print("\n  Turn a setting off for an exercise by listing its id under \"security_baseline\": {\"skip\": [...]}.\n")
    return 0


# ── Applying it ──────────────────────────────────────────────────────────────

def apply_to_lab(facts: dict | None = None, run=None) -> int:
    """`python main.py baseline apply`: put the baseline on a lab that is already built and RUNNING."""
    from core.preflight import host_facts
    facts = facts if facts is not None else host_facts()
    present = {v["Name"]: v for v in facts.get("vms", [])}
    dc = cl.get_dc_name()
    if not enabled():
        print("\n  ! The baseline is turned off, as it ships until a live build has proven it; nothing was changed.\n"
              "    To try it, set \"security_baseline\": {\"enabled\": true} in ACME_Automation_Steps.json and run this again.\n")
        return 1
    if not (present.get(dc, {}).get("Owned") and present[dc].get("State") == "Running"):
        print(f"\n  ! {dc} must exist, belong to this lab and be running (python main.py start); nothing was changed.\n")
        return 1
    joined = cl.get_domain_join().get("workstations") or []
    members = [w for w in joined if present.get(w, {}).get("Owned") and present[w].get("State") == "Running"]
    for w in joined:
        if w not in members:
            print(f"  Note: {w} is not running, so it gets no audit policy and no immediate refresh; "
                  "it takes the GPOs when it next starts.")
    configure_security_baseline(run=run, members=members)
    return 0


# ── Building it ──────────────────────────────────────────────────────────────

def configure_security_baseline(run=None, members=None) -> None:
    """
    Create and link the baseline GPOs on the domain controller, set the audit policy on every domain
    computer, and pull the policy down.  Idempotent.  `run(vm, script)` returns the script's output.
    """
    from core.hyperv_manager import exec_in_vm
    dc = cl.get_dc_name()
    members = list(members if members is not None else (cl.get_domain_join().get("workstations") or []))
    if not enabled():
        print("[Baseline] Disabled in the config ('security_baseline.enabled'); skipped.")
        return
    run = run or (lambda vm, script: exec_in_vm(vm, script, return_output=True, timeout=600))
    print("\n[Baseline] Security baseline")
    for g in plan():
        print(f"[Baseline] {g['name']}: {len(g['settings'])} settings -> {g['target']}")
        ok, failed = parse_results(run(dc, gpo_script(g)))
        if failed:
            raise RuntimeError(f"{g['name']}: {len(failed)} value(s) could not be set: " + explain_failures(failed))
        log.info(f"[Baseline] {g['name']}: {len(ok)} values set")
    for vm, is_dc in [(dc, True)] + [(m, False) for m in members]:
        rows = audit_rows(is_dc)
        if not rows:
            continue
        print(f"[Baseline] Audit policy on {vm}: {len(rows)} subcategories")
        ok, failed = parse_results(run(vm, audit_script(rows)))
        if failed:
            raise RuntimeError(f"audit policy on {vm}: " + "; ".join(f"{f[0]}: {f[1] if len(f) > 1 else ''}" for f in failed))
    for vm in [dc] + members:
        run(vm, "gpupdate /force | Out-Null")             # the computer policy arrives now, not in up to 90 minutes
    print("[Baseline] Done.\n")
