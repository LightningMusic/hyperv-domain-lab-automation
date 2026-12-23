import time

from core.hyperv_manager import exec_in_vm
from config_loader import get_domain_config, get_dc_name, get_safe_mode_password
from utils.logger import get_logger
from utils.powershell_runner import ps_quote

log   = get_logger("ad_installer")
DC_VM = get_dc_name()


def _run_on_dc(ps):
    return exec_in_vm(DC_VM, ps, return_output=True)


def is_ad_installed():
    """True only once the server has actually been PROMOTED (domain role 4/5), not merely
    had the AD DS role added - the role alone is installed before the promotion step."""
    r = _run_on_dc("(Get-CimInstance Win32_ComputerSystem).DomainRole")
    try:
        return int((r or "").strip().splitlines()[-1]) >= 4
    except (ValueError, IndexError):
        return False


def wait_for_dc_ready(timeout=900):
    """Wait until Active Directory itself answers (Get-ADDomain via ADWS), which is
    several minutes after the promotion reboot - an answering hostname is not enough."""
    log.info("[AD] Waiting for Active Directory to answer...")
    start, last_error = time.time(), None
    while time.time() - start < timeout:
        try:
            r = _run_on_dc("Import-Module ActiveDirectory; (Get-ADDomain).DNSRoot")
            if r and r.strip():
                log.info(f"[AD] Active Directory online: {r.strip().splitlines()[-1]}")
                return True
        except Exception as e:
            last_error = str(e).strip().splitlines()[-1] if str(e).strip() else repr(e)
        time.sleep(15)
    raise TimeoutError(f"Active Directory did not come online within {timeout}s (last error: {last_error})")


def verify_ad():
    expected = get_domain_config()["name"].lower()
    r = _run_on_dc("Import-Module ActiveDirectory; (Get-ADDomain).DNSRoot")
    if not r or expected not in r.strip().lower():
        raise RuntimeError(f"AD verification failed: expected domain {expected!r}, got {r!r}")
    log.info(f"[AD] Domain confirmed: {r.strip().splitlines()[-1]}")


def install_active_directory():
    cfg = get_domain_config()
    domain, netbios = cfg["name"], cfg["netbios"]
    log.info(f"[AD] Installing Active Directory: {domain}")

    if is_ad_installed():
        log.info("[AD] Already promoted; confirming it is healthy.")
        wait_for_dc_ready(); verify_ad()
        return

    _run_on_dc("Install-WindowsFeature AD-Domain-Services -IncludeManagementTools")
    try:
        _run_on_dc(f"""
Import-Module ADDSDeployment
$sp=ConvertTo-SecureString {ps_quote(get_safe_mode_password())} -AsPlainText -Force
Install-ADDSForest -DomainName "{domain}" -DomainNetbiosName "{netbios}" -SafeModeAdministratorPassword $sp -InstallDNS -Force
""")
    except Exception as e:
        # The promotion ends with a reboot, which can sever this very session.  That is
        # expected; whether it WORKED is decided below by asking AD, not by this call.
        log.warning(f"[AD] Promotion session ended: {str(e).strip().splitlines()[-1] if str(e).strip() else e!r}")

    wait_for_dc_ready()
    verify_ad()
    log.info("[AD] Active Directory COMPLETE.")
