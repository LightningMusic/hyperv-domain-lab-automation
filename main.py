"""
main.py - ACME Hyper-V Lab Automation

Usage: python main.py [command] [--dry-run] [--yes] [--only router] [--ram-headroom-gb N]

  preflight   read-only audit of the host; changes nothing
  build       stand the lab up (runs preflight first); --only router builds just
              the switch + router VM + NAT as a smoke test
  status      show this lab's VMs (only objects this tool owns)
  destroy     remove the lab (only objects this tool owns)
  verify      read-only check of the RUNNING lab against the config; exit 1 on any failure
  credentials show the generated lab passwords (from .secrets/, never from git)
  rebuild     destroy, then build
  doctor      repair: clear broken VM records left by failed builds, and re-adopt this
              lab's switch if a host reboot cleared its ownership note
  reset       forget the build checkpoint

With no command, an interactive prompt opens.
"""
import argparse
import os
import sys

from prompt_toolkit import prompt

# Resolve project root so all relative paths work regardless of CWD
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

from utils.powershell_runner import run_ps, require_admin
from utils.checkpoint        import reset_state
from core.environment_builder import build_lab, reset_build
from core.preflight           import run_preflight
from core.teardown            import teardown, remove_ghost_records, adopt_untagged_switch
from core                     import ownership


def cmd_preflight(opts):
    print("\n🔎 Preflight (read-only)\n")
    only = getattr(opts, "only", None)
    names = None
    if only == "router":
        from config_loader import get_router_name
        names = [get_router_name()]
    run_preflight(raise_on_fail=False, vm_names=names,
                  ram_headroom_gb=getattr(opts, "ram_headroom_gb", None))


def cmd_build(opts):
    build_lab(only=getattr(opts, "only", None),
              ram_headroom_gb=getattr(opts, "ram_headroom_gb", None))


def cmd_verify(opts):
    print("\n✅ Verify (read-only; checks the running lab against the config)\n")
    from core.verify import run_verify, print_report
    return 0 if print_report(run_verify()) else 1


def cmd_credentials(opts):
    from core import credentials
    try:
        stored = credentials.all_credentials()
    except credentials.CredentialsError as e:
        print(f"\n{e}\n")
        return 1
    labels = {"admin_password": "Administrator (local and domain)",
              "safe_mode_password": "Directory Services Restore Mode"}
    print(f"\n🔑 Lab credentials (stored in {credentials.store_path()}; never in git)\n")
    for key, pw in stored.items():
        label = labels.get(key) or (f"AD user {key.split(':', 1)[1]}" if key.startswith("user:") else key)
        print(f"  {label:<36} {pw}")
    print("\n  Do not paste these into chats, tickets or screenshots.\n")
    return 0


def cmd_destroy(opts):
    print("\n🗑  Destroy lab\n")
    teardown(dry_run=opts.dry_run, assume_yes=opts.yes)


def cmd_rebuild(opts):
    print("\n🔄 Rebuilding lab...\n")
    teardown(dry_run=opts.dry_run, assume_yes=opts.yes)
    if not opts.dry_run:
        build_lab()


def cmd_status(opts):
    print(f"\n📊 Lab VMs (tag '{ownership.tag()}')\n")
    run_ps(rf"""
$vms = Get-VM -ErrorAction SilentlyContinue | Where-Object {{ $_.Notes -match '^{ownership.tag()}(\s|$)' }}
if (-not $vms) {{
    Write-Output "No VMs owned by this lab."
}} else {{
    $vms | Select-Object Name, State, CPUUsage,
        @{{N='MemoryMB'; E={{[math]::Round($_.MemoryAssigned/1MB)}}}},
        @{{N='Uptime';   E={{$_.Uptime}}}} |
        Format-Table -AutoSize
}}
""")


def cmd_doctor(opts):
    print("\n🩺 Doctor\n")
    remove_ghost_records(assume_yes=opts.yes)
    adopt_untagged_switch(assume_yes=opts.yes)


def cmd_reset(opts):
    print("\n🔁 Resetting build checkpoint...\n")
    reset_state()
    reset_build()
    print("Checkpoint reset. Run 'build' to redeploy.\n")


DISPATCH = {
    "preflight": cmd_preflight,
    "build":     cmd_build,
    "verify":    cmd_verify,
    "credentials": cmd_credentials,
    "status":    cmd_status,
    "destroy":   cmd_destroy,
    "rebuild":   cmd_rebuild,
    "doctor":    cmd_doctor,
    "reset":     cmd_reset,
}


def main():
    require_admin()
    os.chdir(PROJECT_ROOT)

    parser = argparse.ArgumentParser(description="ACME Hyper-V Lab Automation Tool")
    parser.add_argument("command", nargs="?", choices=DISPATCH.keys())
    parser.add_argument("--dry-run", action="store_true", help="show what would happen; change nothing")
    parser.add_argument("--yes", action="store_true", help="skip confirmation prompts")
    parser.add_argument("--only", choices=["router"],
                        help="build/preflight only part of the lab (router = switch + router VM + NAT smoke test)")
    parser.add_argument("--ram-headroom-gb", type=int, default=None, metavar="N",
                        help="override preflight.ram_headroom_gb for this run")
    args = parser.parse_args()

    # One-shot mode
    if args.command:
        rc = DISPATCH[args.command](args)
        sys.exit(rc or 0)

    # Interactive mode
    print("\n🧠 ACME Lab Interactive Mode")
    print("Commands: " + ", ".join(DISPATCH))
    print("Add --dry-run to destroy/rebuild to preview.  Type 'help' or 'exit'.\n")

    while True:
        try:
            line = prompt("ACME Lab > ").strip()
            if not line:
                continue
            if line in ("exit", "quit"):
                print("Exiting.")
                break
            if line == "help":
                print(__doc__)
                continue

            tokens = line.split()
            cmd, flags = tokens[0], set(tokens[1:])
            if cmd not in DISPATCH:
                print(f"Unknown command: {cmd}")
                continue
            DISPATCH[cmd](argparse.Namespace(dry_run="--dry-run" in flags, yes="--yes" in flags))

        except KeyboardInterrupt:
            print("\nExiting.")
            break
        except Exception as e:
            print(f"[ERROR] {e}")


if __name__ == "__main__":
    main()
