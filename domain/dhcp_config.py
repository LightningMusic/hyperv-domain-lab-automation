import ipaddress

from core.hyperv_manager import exec_in_vm
from config_loader import get_dhcp_config, get_dc_name
from utils.logger import get_logger
from utils.ps_scripts import render

log       = get_logger("dhcp_config")
DC_VM     = get_dc_name()

def _run_on_dc(ps):
    return exec_in_vm(DC_VM, ps, return_output=True)

def scope_id_for(cfg):
    """Network address of the scope (e.g. 192.168.4.0), from its start IP and mask."""
    return str(ipaddress.ip_network(f'{cfg.get("start_ip","192.168.4.100")}/{cfg.get("subnet_mask","255.255.255.0")}', strict=False).network_address)

def clip_exclusion(rng, scope_start, scope_end):
    """Restrict 'a.b.c.d-e.f.g.h' to the scope's range; None if they do not overlap.
    The DHCP server only accepts exclusions inside the scope, and addresses outside it are never leased anyway."""
    lo, hi = (ipaddress.ip_address(x.strip()) for x in rng.split("-"))
    lo = max(lo, ipaddress.ip_address(scope_start)); hi = min(hi, ipaddress.ip_address(scope_end))
    return None if lo > hi else (str(lo), str(hi))

def is_dhcp_configured(scope_name):
    # The DHCP cmdlets do not exist until the role is installed, so check for the role first.
    r=_run_on_dc(f'if(-not (Get-WindowsFeature DHCP).Installed){{"False"}}else{{'
                 f'$s=Get-DhcpServerv4Scope -EA SilentlyContinue|Where-Object{{$_.Name -eq "{scope_name}"}};'
                 f'if($s){{"True"}}else{{"False"}}}}')
    return bool(r) and r.strip().splitlines()[-1].lower()=="true"

def configure_dhcp():
    cfg=get_dhcp_config(); scope_name=cfg.get("scope_name","AcmeBusiness")
    log.info(f"\n[DHCP] Configuring: {scope_name}\n")
    # Every step below is idempotent and always runs: a half-finished earlier attempt
    # (role installed, scope created, options missing) must be completed, not skipped.
    _run_on_dc("Install-WindowsFeature DHCP -IncludeManagementTools | Out-Null")
    # Post-install steps the role needs before it serves leases: local security groups,
    # tell Server Manager the configuration is done, restart so the groups apply, and
    # authorize this server in Active Directory (an unauthorized DHCP server on a domain
    # controller hands out nothing).
    _run_on_dc("""
Add-DhcpServerSecurityGroup -ErrorAction SilentlyContinue
Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\Microsoft\\ServerManager\\Roles\\12' -Name ConfigurationState -Value 2 -ErrorAction SilentlyContinue
Restart-Service DHCPServer
Add-DhcpServerInDC -ErrorAction SilentlyContinue
""")
    r=_run_on_dc("$fqdn=[System.Net.Dns]::GetHostEntry($env:COMPUTERNAME).HostName; "
                 "if(Get-DhcpServerInDC | Where-Object{$_.DnsName -eq $fqdn}){'True'}else{'False'}")
    if not r or r.strip().splitlines()[-1].lower()!="true": raise RuntimeError("DHCP server was not authorized in Active Directory.")
    # After every later reboot the DHCP service must start AFTER Active Directory, or it gives up
    # ("Unreachable domain" -> "stopped servicing") and the lab hands out no addresses.
    _run_on_dc(render("guest/dhcp_start_after_ad"))
    scope_id=scope_id_for(cfg)
    if not is_dhcp_configured(scope_name):
        _run_on_dc(f'Add-DhcpServerv4Scope -Name "{scope_name}" -StartRange {cfg.get("start_ip","192.168.4.100")} -EndRange {cfg.get("end_ip","192.168.4.200")} -SubnetMask {cfg.get("subnet_mask","255.255.255.0")} -State Active')
    for ex in cfg.get("exclusions",[]):
        clipped=clip_exclusion(ex, cfg.get("start_ip","192.168.4.100"), cfg.get("end_ip","192.168.4.200"))
        if clipped is None:
            log.info(f"[DHCP] Exclusion {ex} is outside the scope range; DHCP never leases it, nothing to add.")
            continue
        s,e=clipped
        _run_on_dc(f'Add-DhcpServerv4ExclusionRange -ScopeId {scope_id} -StartRange {s} -EndRange {e} -ErrorAction SilentlyContinue')
    router=cfg.get("router","192.168.4.1")
    _run_on_dc(f'Set-DhcpServerv4OptionValue -ScopeId {scope_id} -Router {router} -DnsServer {cfg.get("dns_server","192.168.4.3")} -DnsDomain "{cfg.get("dns_domain","ad.acme.edu")}"')
    r=_run_on_dc(f'$s=Get-DhcpServerv4Scope|Where-Object{{$_.Name -eq "{scope_name}"}};'
                 f'if(-not $s){{""}}else{{"{{0}}|{{1}}" -f $s.Name,((Get-DhcpServerv4OptionValue -ScopeId {scope_id} -OptionId 3).Value -join ",")}}')
    if not r or not r.strip(): raise RuntimeError("DHCP verification failed: scope not found.")
    name,_,opt_router=r.strip().splitlines()[-1].partition("|")
    if opt_router.strip()!=router: raise RuntimeError(f"DHCP verification failed: scope router option is {opt_router!r}, expected {router!r}.")
    log.info(f"[DHCP] Scope confirmed: {name} (router {opt_router.strip()})")
    log.info("\n[DHCP] COMPLETE.\n")