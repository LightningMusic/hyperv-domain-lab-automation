import time
from core.hyperv_manager import exec_in_vm, reboot_vm
from config_loader import get_domain_join, get_domain_config, get_dc_name, get_workstation_name, get_admin_password
from utils.powershell_runner import ps_quote

DC_VM          = get_dc_name()
WORKSTATION_VM = get_workstation_name()

def _run_on_vm(vm_name, ps):
    return exec_in_vm(vm_name, ps, return_output=True)

def is_domain_joined(vm_name):
    r=_run_on_vm(vm_name,"(Get-WmiObject Win32_ComputerSystem).PartOfDomain")
    return bool(r) and r.strip().lower()=="true"

def wait_for_dc(domain_name, timeout=600):
    print("[JOIN] Waiting for DC...")
    start=time.time()
    while time.time()-start<timeout:
        try:
            r=_run_on_vm(WORKSTATION_VM, f'Resolve-DnsName "{domain_name}" -EA Stop')
            if r: print("[JOIN] Domain reachable."); return True
        except Exception: pass
        print("[JOIN] Waiting 15s...")
        time.sleep(15)
    raise TimeoutError("Domain controller not reachable.")

def join_machine(vm_name, domain_name):
    print(f"[JOIN] Joining {vm_name} to {domain_name}")
    _run_on_vm(vm_name, f"""
$sp   = ConvertTo-SecureString {ps_quote(get_admin_password())} -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential ({ps_quote("Administrator@" + domain_name)}, $sp)
Add-Computer -DomainName "{domain_name}" -Credential $cred -Force -EA Stop
""")

def wait_for_vm(vm_name, timeout=600):
    # The join takes effect on restart.  Restart from the host (not from inside the
    # remote session, which the reboot would sever) and wait for the guest to return.
    print(f"[JOIN] Restarting {vm_name} to finish the join...")
    reboot_vm(vm_name, timeout_minutes=max(1, timeout // 60))
    print(f"[JOIN] {vm_name} online.")
    return True

def move_to_ou(vm_name, target_ou, domain_name):
    ou_parts=target_ou.split("/")
    ou_dn=",".join([f"OU={p}" for p in reversed(ou_parts)])
    domain_dn=",".join([f"DC={x}" for x in domain_name.split(".")])
    full_dn=f"{ou_dn},{domain_dn}"
    print(f"[JOIN] Moving {vm_name} to {full_dn}")
    _run_on_vm(DC_VM, f"""
Import-Module ActiveDirectory
$c=Get-ADComputer "{vm_name}"
Move-ADObject -Identity $c.DistinguishedName -TargetPath "{full_dn}"
""")

def force_gpupdate(vm_name):
    _run_on_vm(vm_name, "gpupdate /force")

def join_workstations_to_domain():
    join_cfg    = get_domain_join()
    domain_cfg  = get_domain_config()
    domain_name = domain_cfg["name"]
    workstations= join_cfg.get("workstations", [])
    target_ou   = join_cfg.get("target_ou", "CorporateOffice/Computers")

    print("\n[JOIN] Starting domain join process...\n")
    for vm in workstations:
        if is_domain_joined(vm):
            print(f"[JOIN] {vm} already joined. Skipping."); continue
        wait_for_dc(domain_name)
        join_machine(vm, domain_name)
        wait_for_vm(vm)
        move_to_ou(vm, target_ou, domain_name)
        force_gpupdate(vm)
    print("\n[JOIN] Domain join COMPLETE.\n")