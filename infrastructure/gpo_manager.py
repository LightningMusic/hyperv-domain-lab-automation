from core.hyperv_manager import exec_in_vm
from config_loader import get_gpo_config, get_dc_name, get_domain_config, get_admin_password

DC_VM      = get_dc_name()
ADMIN_PASS = get_admin_password()

def _run_on_dc(ps):
    return exec_in_vm(DC_VM, f"Import-Module GroupPolicy\n{ps}", return_output=True)

def _domain_dn():
    domain=get_domain_config()["name"]
    return ",".join([f"DC={p}" for p in domain.split(".")])

def ensure_gpo(name):
    print(f"[GPO] Ensuring GPO: {name}")
    _run_on_dc(f'$g=Get-GPO -Name "{name}" -EA SilentlyContinue; if(-not $g){{New-GPO -Name "{name}" | Out-Null}}')

GPO_NAME = "ACME Baseline Policy"
_SYSTEM_POLICY_KEY = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"

def _ps_quote(s):
    """A PowerShell single-quoted literal (embedded quotes doubled)."""
    return "'" + str(s).replace("'", "''") + "'"

def link_gpo(name):
    target=_domain_dn()
    print(f"[GPO] Linking {name} -> {target}")
    _run_on_dc(f'''
$t = {_ps_quote(target)}
$linked = (Get-GPInheritance -Target $t).GpoLinks | Where-Object {{ $_.DisplayName -eq {_ps_quote(name)} }}
if (-not $linked) {{ New-GPLink -Name {_ps_quote(name)} -Target $t -LinkEnabled Yes -Enforced No | Out-Null }}
''')

def configure_password_policy(cfg):
    p=cfg.get("password_policy",{})
    min_len=p.get("minimum_length",10); max_age=p.get("maximum_age_days",180)
    print("[GPO] Password policy")
    _run_on_dc(f'Import-Module ActiveDirectory; Set-ADDefaultDomainPasswordPolicy -Identity {_ps_quote(get_domain_config()["name"])} '
               f'-MinPasswordLength {int(min_len)} -MaxPasswordAge (New-TimeSpan -Days {int(max_age)})')

def configure_lockout_policy(cfg):
    p=cfg.get("account_lockout",{})
    thr=p.get("threshold",10); dur=p.get("duration_minutes",40); rst=p.get("reset_minutes",30)
    print("[GPO] Lockout policy")
    _run_on_dc(f'Import-Module ActiveDirectory; Set-ADDefaultDomainPasswordPolicy -Identity {_ps_quote(get_domain_config()["name"])} '
               f'-LockoutThreshold {int(thr)} -LockoutDuration (New-TimeSpan -Minutes {int(dur)}) '
               f'-LockoutObservationWindow (New-TimeSpan -Minutes {int(rst)})')

def rename_accounts(cfg):
    # Deliberately not done here: this tool signs in to the DC as the built-in
    # Administrator, so renaming it mid-build would lock the automation out of its own lab.
    # It belongs with the security baseline, where the tool can follow the new name.
    if cfg.get("rename_accounts"):
        print("[GPO] Built-in account renames skipped (deferred to the security baseline step)")

def configure_logon(cfg):
    l=cfg.get("interactive_logon",{}); title=l.get("banner_title",""); msg=l.get("banner_message",""); hide=1 if l.get("hide_last_user",True) else 0
    print("[GPO] Logon policies (in the GPO)")
    _run_on_dc(f"""
$g = {_ps_quote(GPO_NAME)}; $k = {_ps_quote(_SYSTEM_POLICY_KEY)}
Set-GPRegistryValue -Name $g -Key $k -ValueName LegalNoticeCaption -Type String -Value {_ps_quote(title)} | Out-Null
Set-GPRegistryValue -Name $g -Key $k -ValueName LegalNoticeText    -Type String -Value {_ps_quote(msg)} | Out-Null
Set-GPRegistryValue -Name $g -Key $k -ValueName DontDisplayLastUserName -Type DWord -Value {hide} | Out-Null
""")

def configure_inactivity(cfg):
    t=cfg.get("inactivity_timeout_seconds",600)
    _run_on_dc(f"Set-GPRegistryValue -Name {_ps_quote(GPO_NAME)} -Key {_ps_quote(_SYSTEM_POLICY_KEY)} "
               f"-ValueName InactivityTimeoutSecs -Type DWord -Value {int(t)} | Out-Null")

def configure_wallpaper(cfg):
    w=cfg.get("desktop_background",{}); path=w.get("path")
    if not path: return
    r=_run_on_dc(f'if(Test-Path -LiteralPath {_ps_quote(path)}){{"True"}}else{{"False"}}')
    if not r or r.strip().splitlines()[-1].lower()!="true":
        print(f"[GPO] Wallpaper skipped: {path} does not exist yet")
        return
    _run_on_dc(f"""
$g = {_ps_quote(GPO_NAME)}; $k = 'HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Policies\\System'
Set-GPRegistryValue -Name $g -Key $k -ValueName Wallpaper      -Type String -Value {_ps_quote(path)} | Out-Null
Set-GPRegistryValue -Name $g -Key $k -ValueName WallpaperStyle -Type String -Value '4' | Out-Null
""")

def configure_drive_mappings(cfg):
    # Real drive mappings are Group Policy Preferences (XML in SYSVOL), which the security/
    # baseline step builds properly; a 'New-PSDrive' on the DC maps nothing for anyone else.
    if cfg.get("drive_mappings"):
        print("[GPO] Drive mappings deferred (need Group Policy Preferences; not set from the DC)")

def configure_gpo():
    cfg=get_gpo_config()
    print("\n[GPO] Starting GPO configuration...\n")
    ensure_gpo(GPO_NAME); link_gpo(GPO_NAME)
    domain_sec=cfg.get("domain_security",{})
    configure_password_policy(domain_sec); configure_lockout_policy(domain_sec)
    rename_accounts(cfg); configure_logon(cfg); configure_inactivity(cfg)
    configure_wallpaper(cfg); configure_drive_mappings(cfg)
    print("\n[GPO] GPO configuration COMPLETE.\n")