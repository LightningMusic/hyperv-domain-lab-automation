"""
main.py - ACME Hyper-V Lab Automation

Usage: python main.py [command] [name] [image] [--dry-run] [--yes] [--force] [--no-wait] [--only router]
                      [--ram-headroom-gb N] [--profile NAME] [--lab NAME | --config PATH]

  validate    check the config file for mistakes (addresses, OU order, names, clashes with
              other labs on this host); reads no host
  labs        the labs on this host (the default one and labs/*.json), what each needs, and
              any name two of them share; every other command takes --lab NAME to pick one
  new-lab NAME
              make labs/NAME.json: a second lab with its own VM names, switch and domain
              (for a class: one lab per student on a shared host)
  preflight   read-only audit of the host; changes nothing
  profiles    what each resource profile (standard, small ...) needs, and which fit the free RAM now
  resize      give an existing, STOPPED lab the memory sizes of a profile (memory only; nothing is rebuilt)
  activate    ask each RUNNING lab VM to activate its evaluation Windows online (a fresh Windows 11
              evaluation reads as expired until it has; the build does this at its end)
  baseline [apply]
              list what the security baseline (hardening GPOs + audit policy) sets and why;
              `baseline apply` puts it on a lab that is built and running
  build       stand the lab up (runs preflight first); --only router builds just
              the switch + router VM + NAT as a smoke test
  status      show this lab's VMs (only objects this tool owns)
  destroy     remove the lab (only objects this tool owns)
  verify      read-only check of the RUNNING lab against the config; exit 1 on any failure
  credentials show the generated lab passwords (from .secrets/, never from git)
  rebuild     destroy, then build

  start       start the lab: router, then domain controller, then workstation (waits for each)
  stop        stop it in the reverse order (graceful; --force powers off)
  snapshot NAME     checkpoint every lab VM together (e.g. a known-good 'baseline')
  snapshots         list the snapshot sets
  restore NAME      roll every lab VM back to a snapshot (discards what happened since)
  snapshot-delete NAME
  golden status|build|verify|delete [IMAGE]
              golden images: install Windows once, build lab VMs as differencing disks on it
              (on in the shipped config for the two Server images: "golden_images":
              {"enabled": true, "images": ["server-core", "server-desktop"]})
  doctor      repair: clear broken VM records left by failed builds, and re-adopt this
              lab's switch if a host reboot cleared its ownership note
  reset       forget the build checkpoint

With no command, an interactive prompt opens.
"""
import argparse
import os
import shlex
import sys

from prompt_toolkit import prompt

# Resolve project root so all relative paths work regardless of CWD
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

def _never_crash_on_output():
    """
    The commands print a few decorative symbols.  When output is redirected (`main.py verify > report.txt`,
    a pipe, CI) Windows hands Python a legacy code page such as cp1252 that cannot encode them, and the
    command died with UnicodeEncodeError before doing anything.  A character that cannot be encoded now
    becomes '?'; a terminal that can show it still does.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass                                  # not a stream that can be reconfigured (replaced by a test harness)


_never_crash_on_output()


def _choose_lab_first(argv):
    """
    Pick the lab (--lab NAME / --config PATH) BEFORE the rest of the tool is imported: several modules read the
    lab's VM and switch names the moment they are imported, so one process works on one lab.  Quits with a
    plain message if the lab does not exist; the full argument parsing happens later in main().
    """
    import config_loader
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--lab")
    pre.add_argument("--config")
    try:
        known, _ = pre.parse_known_args(argv)
    except SystemExit:                                         # a malformed flag: the real parser reports it properly
        return
    try:
        config_loader.select(lab=known.lab, config=known.config)
    except (ValueError, FileNotFoundError) as e:               # ConfigError is a ValueError
        print(f"\n  ! {e}\n")
        sys.exit(1)


_choose_lab_first(sys.argv[1:])

from utils.powershell_runner import run_ps, require_admin
from utils.checkpoint        import reset_state
from core.environment_builder import build_lab, reset_build
from core.preflight           import run_preflight
from core.teardown            import teardown, remove_ghost_records, adopt_untagged_switch
from core                     import ownership
from core                     import lifecycle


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


def cmd_validate(opts):
    print("\n📋 Validate the configuration (reads the config file only)\n")
    from core import config_check, labs
    return 0 if config_check.print_report(labs.issues_for_active()) else 1


def cmd_labs(opts):
    print("\n🧪 Labs on this host (reads config files only)")
    from core import labs
    return labs.show_labs()


def cmd_new_lab(opts):
    print("\n🧪 New lab\n")
    from core import labs
    return labs.new_lab(opts.name, dry_run=opts.dry_run)


def cmd_profiles(opts):
    print("\n🧮 Resource profiles (read-only)")
    from core import profiles
    return profiles.show_profiles()


def cmd_resize(opts):
    print("\n↕  Resize lab memory\n")
    from core import profiles
    return profiles.resize_lab(dry_run=opts.dry_run)


BASELINE_USAGE = ("usage:  python main.py baseline          list what the security baseline sets, and why (read-only)\n"
                  "        python main.py baseline apply    put it on a lab that is built and running")


def cmd_baseline(opts):
    from infrastructure import security_baseline
    action = opts.name or "show"
    if action == "show":
        print("\n🛡  Security baseline (read-only)")
        return security_baseline.show()
    if action == "apply":
        print("\n🛡  Apply the security baseline\n")
        return security_baseline.apply_to_lab()
    raise lifecycle.LifecycleError(f"unknown baseline action '{action}'\n" + BASELINE_USAGE)


def cmd_activate(opts):
    print("\n🔑 Activate the lab's Windows (evaluation licenses)\n")
    from infrastructure import activation
    return activation.apply_to_lab()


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


def _name(opts):
    name = getattr(opts, "name", None)
    if not name:
        raise lifecycle.LifecycleError("this command needs a snapshot name, e.g.  python main.py snapshot baseline")
    return name


def cmd_start(opts):
    print("\n▶  Start lab\n")
    return lifecycle.start_lab(wait=not opts.no_wait, ram_headroom_gb=opts.ram_headroom_gb, dry_run=opts.dry_run)


def cmd_stop(opts):
    print("\n⏹  Stop lab\n")
    return lifecycle.stop_lab(force=opts.force, dry_run=opts.dry_run)


def cmd_snapshot(opts):
    print("\n📸 Snapshot\n")
    return lifecycle.take_snapshot(_name(opts), dry_run=opts.dry_run)


def cmd_snapshots(opts):
    print("\n📸 Snapshots\n")
    return lifecycle.show_snapshots()


def cmd_restore(opts):
    print("\n⏪ Restore snapshot\n")
    return lifecycle.restore_snapshot(_name(opts), assume_yes=opts.yes, dry_run=opts.dry_run)


def cmd_snapshot_delete(opts):
    print("\n🗑  Delete snapshot\n")
    return lifecycle.delete_snapshot(_name(opts), assume_yes=opts.yes, dry_run=opts.dry_run)


GOLDEN_USAGE = ("usage:  python main.py golden status\n"
                "        python main.py golden build [IMAGE]    (default: every image the lab needs)\n"
                "        python main.py golden verify [IMAGE]   boot a throwaway VM from an image and check it\n"
                "        python main.py golden delete IMAGE\n"
                "  IMAGE is one of: server-core, server-desktop, client")


def cmd_golden(opts):
    from core import golden
    action = opts.name or "status"
    keys = [opts.target] if opts.target else golden.build_order(golden.keys_for())
    try:
        if action == "status":
            print("\n💿 Golden images\n")
            return golden.show_status()
        if action == "build":
            print("\n💿 Build golden images\n")
            rc = 0
            for key in keys:
                rc = golden.build_image(key, force=opts.force, dry_run=opts.dry_run,
                                        ram_headroom_gb=opts.ram_headroom_gb) or rc
            return rc
        if action == "verify":
            print("\n💿 Check golden images\n")
            rc = 0
            for key in keys:
                rc = golden.verify_image(key, ram_headroom_gb=opts.ram_headroom_gb) or rc
            return rc
        if action == "delete":
            if not opts.target:
                raise lifecycle.LifecycleError("golden delete needs an image name\n" + GOLDEN_USAGE)
            return golden.delete_image(opts.target, assume_yes=opts.yes, dry_run=opts.dry_run)
        raise lifecycle.LifecycleError(f"unknown golden action '{action}'\n" + GOLDEN_USAGE)
    except golden.GoldenError as e:
        print(f"\n  ! {e}\n")
        return 1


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
    "validate":  cmd_validate,
    "labs":      cmd_labs,
    "new-lab":   cmd_new_lab,
    "preflight": cmd_preflight,
    "profiles":  cmd_profiles,
    "resize":    cmd_resize,
    "baseline":  cmd_baseline,
    "activate":  cmd_activate,
    "build":     cmd_build,
    "verify":    cmd_verify,
    "credentials": cmd_credentials,
    "status":    cmd_status,
    "destroy":   cmd_destroy,
    "rebuild":   cmd_rebuild,
    "doctor":    cmd_doctor,
    "reset":     cmd_reset,
    "start":     cmd_start,
    "stop":      cmd_stop,
    "snapshot":  cmd_snapshot,
    "snapshots": cmd_snapshots,
    "restore":   cmd_restore,
    "snapshot-delete": cmd_snapshot_delete,
    "golden":    cmd_golden,
}


def build_parser():
    parser = argparse.ArgumentParser(prog="main.py", description="ACME Hyper-V Lab Automation Tool")
    parser.add_argument("command", nargs="?", choices=DISPATCH.keys())
    parser.add_argument("name", nargs="?", help="snapshot name (snapshot, restore, snapshot-delete), golden action (status, build, verify, delete), baseline action (show, apply) or the new lab's name (new-lab)")
    parser.add_argument("target", nargs="?", help="golden: the image (server-core, server-desktop, client)")
    parser.add_argument("--dry-run", action="store_true", help="show what would happen; change nothing")
    parser.add_argument("--yes", action="store_true", help="skip confirmation prompts")
    parser.add_argument("--force", action="store_true",
                        help="stop: power the VMs off instead of a graceful shutdown; golden build: remove a leftover build VM and rebuild")
    parser.add_argument("--no-wait", action="store_true", help="start: do not wait for each guest to answer")
    parser.add_argument("--only", choices=["router"],
                        help="build/preflight only part of the lab (router = switch + router VM + NAT smoke test)")
    parser.add_argument("--ram-headroom-gb", type=int, default=None, metavar="N",
                        help="override the RAM kept free for the host (preflight.ram_headroom_gb, or the profile's) for this run")
    parser.add_argument("--profile", default=None, metavar="NAME",
                        help="resource profile for this run (see 'profiles'); default: resource_profile in the config")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--lab", default=None, metavar="NAME",
                       help="work on the lab labs/NAME.json instead of the default lab (see 'labs' and 'new-lab')")
    which.add_argument("--config", default=None, metavar="PATH",
                       help="work on the lab in this config file (it must be inside the project folder)")
    return parser


# Failures a person can act on.  They are reported in a few plain lines (the full detail is in the log)
# instead of a Python traceback; anything else is a bug and still shows its traceback.
EXPECTED_FAILURES = (RuntimeError, TimeoutError, FileNotFoundError, ValueError)


def explain_failure(error: BaseException, command: str, limit: int = 12) -> str:
    """What to show a person when `command` fails with an expected error.  Pure."""
    lines = [ln.rstrip() for ln in str(error).strip().splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith("CMD:")]               # the PowerShell source is noise here
    shown = lines[:limit] + (["..."] if len(lines) > limit else [])
    text = "\n".join(f"  ! {ln}" if i == 0 else f"    {ln}" for i, ln in enumerate(shown)) or f"  ! {type(error).__name__}"
    hint = "  A failed build can simply be run again: it picks up where it stopped.\n" if command in ("build", "rebuild") else ""
    return f"\n{text}\n\n{hint}  Details: logs/deployment.log\n"


def run_command(opts) -> int:
    """Run one command; return its exit code.  Expected failures print a short explanation."""
    try:
        import config_loader
        # The lab was chosen when the program started (see _choose_lab_first).  A command line that names another
        # one (interactive mode) cannot switch: modules already hold this lab's names.
        wanted = config_loader.selection_path(getattr(opts, "lab", None), getattr(opts, "config", None)) \
            if (getattr(opts, "lab", None) or getattr(opts, "config", None)) else None
        if wanted is not None and wanted != config_loader.active_config_path():
            raise config_loader.ConfigError(
                f"This session works on {config_loader.active_config_path().name}; to work on {wanted.name} start the "
                f"tool again with --lab (python main.py --lab NAME ...). One session, one lab.")
        config_loader.set_profile_override(getattr(opts, "profile", None))        # unknown name -> ConfigError, explained below
        return DISPATCH[opts.command](opts) or 0
    except lifecycle.LifecycleError as e:
        print(f"\n  ! {e}\n")
        return 1
    except EXPECTED_FAILURES as e:
        print(explain_failure(e, opts.command))
        return 1


def main():
    require_admin()
    os.chdir(PROJECT_ROOT)

    parser = build_parser()
    args = parser.parse_args()

    # One-shot mode
    if args.command:
        sys.exit(run_command(args))

    # Interactive mode
    import config_loader
    print(f"\n🧠 ACME Lab Interactive Mode   (lab: {config_loader.get_lab_id()}; another lab: start with --lab NAME)")
    print("Commands: " + ", ".join(DISPATCH))
    print("Any command takes the same flags as on the command line (--dry-run, --yes, --force ...).  Type 'help' or 'exit'.\n")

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

            try:
                opts = parser.parse_args(shlex.split(line))
            except SystemExit:                       # argparse already printed what was wrong
                continue
            if not opts.command:
                continue
            run_command(opts)

        except KeyboardInterrupt:
            print("\nExiting.")
            break
        except Exception as e:
            print(f"[ERROR] {e}")


if __name__ == "__main__":
    main()
