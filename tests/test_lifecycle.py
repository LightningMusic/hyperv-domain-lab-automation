"""
Offline tests of core/lifecycle.py (start / stop / snapshot / restore) - no Hyper-V, no VMs.

The rules that decide WHAT may be touched are pure functions of host facts; the flows are
exercised against a fake Hyper-V layer that records every command it is asked to run.
"""
import contextlib
import io
import unittest
import unittest.mock as m

import config_loader as cl
import core.lifecycle as lc
from core import ownership

ROUTER, DC, WS = lc.start_order()


def facts(states=None, owned=None, free_gb=40.0):
    """Host facts for the three lab VMs.  states: name -> power state; owned: name -> bool."""
    states = {ROUTER: "Off", DC: "Off", WS: "Off", **(states or {})}
    owned = owned or {}
    vms = [{"Name": n, "State": s, "Owned": owned.get(n, True)} for n, s in states.items()]
    return {"vms": vms, "freeMemGB": free_gb}


def rows(*triples):
    return [(vm, snap, "2026-12-23T10:00:00.0000000-06:00") for vm, snap in triples]


def full_set(name):
    return [(vm, f"{lc.prefix()}{name}") for vm in lc.start_order()]


class NameTests(unittest.TestCase):
    def test_good_names(self):
        for n in ("baseline", "week-3_lab.1", "A", "x" * 40):
            self.assertEqual(lc.check_name(n), n)

    def test_bad_names_are_refused(self):
        for n in ("", None, " x", "a b", "a;b", "a'b", 'a"b', "../x", "a/b", "x" * 41, "-bad", "a`b", "a$b"):
            with self.assertRaises(lc.LifecycleError, msg=repr(n)):
                lc.check_name(n)

    def test_label_carries_the_lab_tag(self):
        self.assertEqual(lc.label("baseline"), f"{ownership.tag()}:baseline")
        self.assertEqual(lc.label("baseline"), "hvlab:acme:baseline")


class OrderAndPlanTests(unittest.TestCase):
    def test_start_is_router_then_dc_then_workstation_and_stop_is_the_reverse(self):
        self.assertEqual(lc.start_order(), [ROUTER, DC, WS])
        self.assertEqual(lc.stop_order(), [WS, DC, ROUTER])

    def test_plan_start_skips_running_and_keeps_order(self):
        self.assertEqual(lc.plan_start(facts())["start"], [ROUTER, DC, WS])
        self.assertEqual(lc.plan_start(facts({DC: "Running"}))["start"], [ROUTER, WS])
        self.assertEqual(lc.plan_start(facts({ROUTER: "Running", DC: "Running", WS: "Running"}))["start"], [])

    def test_plan_stop_only_running_in_reverse(self):
        self.assertEqual(lc.plan_stop(facts({ROUTER: "Running", WS: "Running"}))["stop"], [WS, ROUTER])
        self.assertEqual(lc.plan_stop(facts())["stop"], [])

    def test_a_vm_that_is_not_ours_is_a_problem_and_never_planned(self):
        f = facts({DC: "Running"}, owned={DC: False})
        self.assertTrue(any("not owned" in p for p in lc.plan_stop(f)["problems"]))
        self.assertNotIn(DC, lc.plan_stop(f)["stop"])
        self.assertNotIn(DC, lc.plan_start(f)["start"])

    def test_a_missing_vm_is_a_problem(self):
        f = facts()
        f["vms"] = [v for v in f["vms"] if v["Name"] != WS]
        self.assertTrue(any(WS in p and "does not exist" in p for p in lc.plan_start(f)["problems"]))


class SnapshotSetTests(unittest.TestCase):
    def test_parse_rows(self):
        text = f"snap|{ROUTER}|hvlab:acme:baseline|2026-12-23T10:00:00.0000000-06:00\nnoise\nsnap|{DC}|x|t"
        self.assertEqual(lc.parse_snapshot_rows(text),
                         [(ROUTER, "hvlab:acme:baseline", "2026-12-23T10:00:00.0000000-06:00"), (DC, "x", "t")])

    def test_only_our_tagged_checkpoints_form_sets(self):
        r = rows(*full_set("baseline"),
                 (DC, "Before the update"),                       # a checkpoint someone made by hand
                 (WS, "hvlab:other:x"),                           # another lab's tag
                 ("OtherLab-DC", f"{lc.prefix()}baseline"))      # a VM that is not ours
        sets = lc.snapshot_sets(r)
        self.assertEqual(list(sets), ["baseline"])
        self.assertTrue(sets["baseline"]["complete"])
        self.assertEqual(set(sets["baseline"]["vms"]), {ROUTER, DC, WS})

    def test_incomplete_set_is_flagged(self):
        sets = lc.snapshot_sets(rows((ROUTER, f"{lc.prefix()}partial"), (DC, f"{lc.prefix()}partial")))
        self.assertFalse(sets["partial"]["complete"])

    def test_plan_snapshot_rules(self):
        self.assertEqual(lc.plan_snapshot(facts(), {}, "baseline"), [])
        running = {ROUTER: "Running", DC: "Running", WS: "Running"}
        self.assertEqual(lc.plan_snapshot(facts(running), {}, "baseline"), [])
        mixed = lc.plan_snapshot(facts({DC: "Running"}), {}, "baseline")
        self.assertTrue(mixed and "different power states" in mixed[0])
        saved = lc.plan_snapshot(facts({DC: "Saved"}), {}, "baseline")
        self.assertTrue(saved and "Saved" in saved[0])
        dup = lc.plan_snapshot(facts(), {"baseline": {"vms": {}, "complete": True}}, "baseline")
        self.assertTrue(dup and "already exists" in dup[0])
        self.assertTrue(lc.plan_snapshot(facts(owned={WS: False}), {}, "baseline"))   # not ours -> refuse
        with self.assertRaises(lc.LifecycleError):
            lc.plan_snapshot(facts(), {}, "bad name")

    def test_plan_restore_rules(self):
        complete = lc.snapshot_sets(rows(*full_set("good")))
        partial = lc.snapshot_sets(rows((ROUTER, f"{lc.prefix()}half")))
        self.assertEqual(lc.plan_restore(complete, "good"), [])
        self.assertIn("no snapshot", lc.plan_restore(complete, "missing")[0])
        self.assertIn("incomplete", lc.plan_restore(partial, "half")[0])


class FakeHost:
    """Records every PowerShell command; stands in for run_ps, start_vm and the readiness wait."""
    def __init__(self):
        self.commands, self.started, self.waited = [], [], []

    def run_ps(self, command, **kw):
        self.commands.append(command)
        return ""

    def start_vm(self, name, first_boot=False):
        self.started.append((name, first_boot))

    def wait_ready(self, name, timeout_minutes):
        self.waited.append(name)
        return True, "ok"

    def patches(self):
        return [m.patch.object(lc, "run_ps", self.run_ps), m.patch.object(lc, "start_vm", self.start_vm),
                m.patch.object(lc, "_wait_ready", self.wait_ready), m.patch.object(lc.ownership, "assert_vm_allowed")]


class HostCase(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        for p in self.host.patches():
            p.start()
            self.addCleanup(p.stop)

    def quiet(self, fn, *a, **k):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = fn(*a, **k)
        return rc, buf.getvalue()


class StartTests(HostCase):
    def test_starts_in_order_never_presses_the_boot_key_and_waits_for_each(self):
        rc, _ = self.quiet(lc.start_lab, facts=facts())
        self.assertEqual(rc, 0)
        self.assertEqual(self.host.started, [(ROUTER, False), (DC, False), (WS, False)])
        self.assertEqual(self.host.waited, [ROUTER, DC, WS])

    def test_only_what_is_not_running_is_started(self):
        self.quiet(lc.start_lab, facts=facts({ROUTER: "Running"}))
        self.assertEqual([n for n, _ in self.host.started], [DC, WS])

    def test_already_running_is_a_noop(self):
        rc, out = self.quiet(lc.start_lab, facts=facts({ROUTER: "Running", DC: "Running", WS: "Running"}))
        self.assertEqual((rc, self.host.started), (0, []))
        self.assertIn("already running", out)

    def test_not_enough_ram_starts_nothing(self):
        rc, out = self.quiet(lc.start_lab, facts=facts(free_gb=5.0))
        self.assertEqual((rc, self.host.started), (1, []))
        self.assertIn("free RAM", out)

    def test_headroom_can_be_lowered_for_one_run(self):
        rc, _ = self.quiet(lc.start_lab, facts=facts(free_gb=12.0), ram_headroom_gb=1)
        self.assertEqual(rc, 0)

    def test_dry_run_starts_nothing(self):
        rc, out = self.quiet(lc.start_lab, facts=facts(), dry_run=True)
        self.assertEqual((rc, self.host.started), (0, []))
        self.assertIn("Dry run", out)

    def test_no_wait_skips_the_readiness_check(self):
        self.quiet(lc.start_lab, facts=facts(), wait=False)
        self.assertEqual(self.host.waited, [])
        self.assertEqual(len(self.host.started), 3)

    def test_a_foreign_vm_blocks_the_whole_start(self):
        rc, _ = self.quiet(lc.start_lab, facts=facts(owned={DC: False}))
        self.assertEqual((rc, self.host.started), (1, []))


    def test_a_vm_that_started_but_is_not_ready_fails_the_command(self):
        self.host.wait_ready = lambda name, timeout_minutes: (False, "no DHCP lease yet") if name == WS else (True, "ok")
        with m.patch.object(lc, "_wait_ready", self.host.wait_ready):
            rc, out = self.quiet(lc.start_lab, facts=facts())
        self.assertEqual(rc, 1)
        self.assertIn("NOT ready", out)
        self.assertIn("no DHCP lease yet", out)
        self.assertEqual(len(self.host.started), 3, "the others are still started")


class Clock:
    """A fake clock so the readiness loop runs instantly."""
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class ReadinessTests(unittest.TestCase):
    def wait(self, name, probe, repair=None, minutes=10, answers=True):
        clock, repairs = Clock(), []
        with m.patch("config_loader.get_admin_password", return_value="x"), \
             m.patch.object(lc, "is_windows_installed", return_value=answers):
            result = lc._wait_ready(name, minutes, sleep=clock.sleep, now=clock.now, probe=probe,
                                    repair=repair or repairs.append)
        return result, repairs, clock.t

    def test_no_stored_credentials_means_cannot_tell(self):
        from core import credentials
        with m.patch("config_loader.get_admin_password", side_effect=credentials.CredentialsError("none")), \
             m.patch.object(lc, "is_windows_installed") as ready:
            self.assertEqual(lc._wait_ready(DC, 5), (None, ""))
            ready.assert_not_called()

    def test_ready_immediately(self):
        result, repairs, _ = self.wait(DC, lambda n: (True, "all good"))
        self.assertEqual(result, (True, "all good"))
        self.assertEqual(repairs, [])

    def test_a_guest_that_never_answers_times_out_with_a_reason(self):
        (ok, detail), _, elapsed = self.wait(DC, lambda n: (True, ""), answers=False, minutes=5)
        self.assertFalse(ok)
        self.assertIn("not answering", detail)
        self.assertGreaterEqual(elapsed, 300)

    def test_a_dc_whose_directory_is_not_answering_yet_is_waited_for_not_poked(self):
        # live: ADWS reported Running a while before it listened ('Server instance not found on the given port')
        states = iter([(False, "services are running but Active Directory is not answering queries yet"),
                       (True, "all services running, directory answering, DHCP serving")])
        result, repairs, _ = self.wait(DC, lambda n: next(states))
        self.assertTrue(result[0])
        self.assertEqual(repairs, [])

    def test_the_dc_probe_asks_the_directory_not_just_the_service_manager(self):
        text = lc.render("probes/ready_dc")
        self.assertIn("Get-ADDomain", text)

    def test_a_dc_still_starting_is_waited_for_not_poked(self):
        states = iter([(False, "not running yet: DHCPServer"), (False, "not running yet: DNS"), (True, "all services running, DHCP serving")])
        result, repairs, _ = self.wait(DC, lambda n: next(states))
        self.assertTrue(result[0])
        self.assertEqual(repairs, [], "a service that is merely starting only needs time")

    def test_a_dhcp_server_that_gave_up_is_restarted_not_just_waited_for(self):
        # exactly what happened live: DHCP started before AD DS, logged 'Authorization failure, stopped servicing'
        stuck = (False, "DHCP server is running but stopped servicing (it started before Active Directory was up)")
        states = iter([stuck, stuck, (True, "all services running, DHCP serving")])
        result, repairs, _ = self.wait(DC, lambda n: next(states))
        self.assertTrue(result[0])
        self.assertEqual(repairs, [DC])

    def test_a_workstation_without_a_lease_is_asked_to_renew_about_once_a_minute(self):
        calls = {"n": 0}

        def probe(n):
            calls["n"] += 1
            return (True, "address 192.168.4.100") if calls["n"] > 12 else (False, "no DHCP lease yet (address 169.254.86.147)")
        result, repairs, elapsed = self.wait(WS, probe)
        self.assertTrue(result[0])
        self.assertGreaterEqual(len(repairs), 2)
        self.assertLessEqual(len(repairs), 4, "not hammered: at most one repair a minute")

    def test_a_failing_repair_does_not_stop_the_wait(self):
        def boom(name):
            raise RuntimeError("no lease yet")
        (ok, detail), _, _ = self.wait(WS, lambda n: (False, "no DHCP lease yet"), repair=boom, minutes=3)
        self.assertFalse(ok)
        self.assertEqual(detail, "no DHCP lease yet")

    def test_a_probe_that_errors_is_a_not_ready_not_a_crash(self):
        def probe(n):
            raise RuntimeError("PSDirect timed out")
        (ok, detail), _, _ = self.wait(ROUTER, probe, minutes=1)
        self.assertFalse(ok)
        self.assertIn("readiness check failed", detail)

    def test_parse_ready(self):
        self.assertEqual(lc.parse_ready("ready=True\ndetail=fine"), (True, "fine"))
        self.assertEqual(lc.parse_ready("ready=False\ndetail=x=y"), (False, "x=y"))
        self.assertEqual(lc.parse_ready(""), (False, ""))
        self.assertEqual(lc.parse_ready(None), (False, ""))

    def test_every_role_has_a_probe_and_a_vm_of_unknown_role_is_not_blocked(self):
        self.assertEqual(set(lc.READY_PROBES), {"router", "domain_controller", "workstation"})
        with m.patch.object(lc, "_role_of", return_value="storage"):
            self.assertTrue(lc.guest_ready("whatever")[0])

    def test_guest_ready_runs_the_probe_for_the_vms_role(self):
        for vm_name, probe in ((ROUTER, "ready_router"), (DC, "ready_dc"), (WS, "ready_workstation")):
            with m.patch.object(lc, "exec_in_vm", return_value="ready=True\ndetail=ok") as run:
                self.assertEqual(lc.guest_ready(vm_name), (True, "ok"))
            self.assertEqual(run.call_args.args[1], lc.render(f"probes/{probe}"))

    def test_the_repairs_run_the_right_guest_scripts(self):
        for vm_name, script in ((WS, "guest/dhcp_renew"), (DC, "guest/dhcp_restart")):
            with m.patch.object(lc, "exec_in_vm") as run:
                lc._repair(vm_name)
            self.assertEqual(run.call_args.args[1], lc.render(script))
        with m.patch.object(lc, "exec_in_vm") as run:
            lc._repair(ROUTER)
        run.assert_not_called()


class CleanRestartTests(unittest.TestCase):
    """reboot_vm restarts a guest the way a person would, never like a power cycle."""

    def restart(self, **kw):
        import core.hyperv_manager as hv
        commands = []
        boot_times = iter(["2026-12-24T07:00:00", "2026-12-24T07:05:00"])      # before, then after the restart
        with m.patch.object(hv, "_vm_record", return_value={"Name": DC, "State": "Running", "Owned": True}), \
             m.patch.object(hv, "_guest_boot_time", side_effect=lambda n: next(boot_times)), \
             m.patch.object(hv, "run_ps", side_effect=lambda c, **k: commands.append(c)), \
             m.patch.object(hv.time, "sleep"):
            hv.reboot_vm(DC, **kw)
        return commands

    def test_the_restart_is_a_clean_guest_reboot_not_a_reset(self):
        # Restart-VM without -Type RESETS the VM (the guest logs Kernel-Power 41, 'rebooted without
        # cleanly shutting down'), and a registry change made seconds earlier can be lost.  Seen live.
        (cmd,) = self.restart()
        self.assertIn("Restart-VM", cmd)
        self.assertIn("-Type Reboot", cmd)
        self.assertNotIn("Reset", cmd)
        self.assertNotIn("TurnOff", cmd)

    def test_it_waits_for_the_boot_time_to_change(self):
        self.assertEqual(len(self.restart()), 1)

    def test_a_vm_that_is_not_ours_is_never_restarted(self):
        import core.hyperv_manager as hv
        with m.patch.object(hv, "_vm_record", return_value={"Name": DC, "State": "Running", "Owned": False}), \
             m.patch.object(hv, "run_ps") as run:
            with self.assertRaises(ownership.OwnershipError):
                hv.reboot_vm(DC)
        run.assert_not_called()


class DhcpStartsAfterAdTests(unittest.TestCase):
    def test_the_build_step_sets_a_dependency_on_ad_and_a_delayed_start_and_keeps_the_existing_dependencies(self):
        text = lc.render("guest/dhcp_start_after_ad")
        self.assertIn("NTDS", text)
        self.assertIn("depend=", text)
        self.assertIn("delayed-auto", text)
        self.assertIn("$deps + 'NTDS'", text, "must ADD to the existing dependencies, not replace them")
        self.assertIn("-notcontains 'NTDS'", text, "idempotent: a second run changes nothing")

    def test_the_build_runs_it_after_authorizing_the_server(self):
        src = (cl.PROJECT_ROOT / "domain" / "dhcp_config.py").read_text(encoding="utf-8")
        self.assertIn('render("guest/dhcp_start_after_ad")', src)
        self.assertLess(src.index("Add-DhcpServerInDC"), src.index("dhcp_start_after_ad"))


class StopTests(HostCase):
    def test_graceful_stop_in_reverse_order(self):
        rc, _ = self.quiet(lc.stop_lab, facts=facts({ROUTER: "Running", DC: "Running", WS: "Running"}))
        self.assertEqual(rc, 0)
        stops = self.host.commands
        self.assertEqual([next(n for n in (WS, DC, ROUTER) if f"'{n}'" in c) for c in stops], [WS, DC, ROUTER])
        self.assertTrue(all("-TurnOff" not in c for c in stops))

    def test_force_powers_off(self):
        self.quiet(lc.stop_lab, force=True, facts=facts({DC: "Running"}))
        self.assertEqual(len(self.host.commands), 1)
        self.assertIn("-TurnOff", self.host.commands[0])

    def test_only_running_vms_are_stopped(self):
        self.quiet(lc.stop_lab, facts=facts({DC: "Running"}))
        self.assertEqual(len(self.host.commands), 1)
        self.assertIn(f"'{DC}'", self.host.commands[0])

    def test_nothing_running_is_a_noop(self):
        rc, out = self.quiet(lc.stop_lab, facts=facts())
        self.assertEqual((rc, self.host.commands), (0, []))
        self.assertIn("already stopped", out)

    def test_dry_run_and_foreign_vm(self):
        rc, _ = self.quiet(lc.stop_lab, dry_run=True, facts=facts({DC: "Running"}))
        self.assertEqual((rc, self.host.commands), (0, []))
        rc, _ = self.quiet(lc.stop_lab, facts=facts({DC: "Running"}, owned={DC: False}))
        self.assertEqual((rc, self.host.commands), (1, []))

    def test_a_vm_that_will_not_stop_is_reported_with_the_way_out(self):
        def boom(c, **k):
            raise RuntimeError("PowerShell timed out after 300s")
        with m.patch.object(lc, "run_ps", boom):
            rc, out = self.quiet(lc.stop_lab, facts=facts({DC: "Running"}))
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)


class SnapshotFlowTests(HostCase):
    def test_takes_one_checkpoint_per_vm_in_order_with_quoted_names(self):
        rc, _ = self.quiet(lc.take_snapshot, "baseline", facts=facts(), sets={})
        self.assertEqual(rc, 0)
        cmds = self.host.commands
        self.assertEqual(len(cmds), 3)
        for vm, c in zip((ROUTER, DC, WS), cmds):
            self.assertIn(f"-VMName '{vm}'" if "-VMName" in c else f"-Name '{vm}'", c)
            self.assertIn("'hvlab:acme:baseline'", c)
            self.assertIn("Checkpoint-VM", c)

    def test_refusals_take_nothing(self):
        for f, s in ((facts({DC: "Running"}), {}), (facts(), {"baseline": {"vms": {}, "complete": True}}),
                     (facts(owned={WS: False}), {})):
            rc, _ = self.quiet(lc.take_snapshot, "baseline", facts=f, sets=s)
            self.assertEqual(rc, 1)
        self.assertEqual(self.host.commands, [])

    def test_bad_name_raises_before_anything_runs(self):
        with self.assertRaises(lc.LifecycleError):
            lc.take_snapshot("a b", facts=facts(), sets={})
        self.assertEqual(self.host.commands, [])

    def test_dry_run(self):
        rc, _ = self.quiet(lc.take_snapshot, "baseline", dry_run=True, facts=facts(), sets={})
        self.assertEqual((rc, self.host.commands), (0, []))

    def test_listing_shows_complete_and_incomplete_sets(self):
        sets = lc.snapshot_sets(rows(*full_set("good"), (ROUTER, f"{lc.prefix()}half")))
        rc, out = self.quiet(lc.show_snapshots, sets)
        self.assertEqual(rc, 0)
        self.assertIn("good", out); self.assertIn("complete", out); self.assertIn("INCOMPLETE", out)
        rc, out = self.quiet(lc.show_snapshots, {})
        self.assertIn("No snapshots", out)

    def test_read_snapshots_ignores_everything_that_is_not_ours(self):
        text = "\n".join([f"snap|{vm}|{lc.prefix()}base|2026-01-01T00:00:00.0000000Z" for vm in lc.start_order()] +
                         [f"snap|{DC}|Manual checkpoint|2026-01-02T00:00:00.0000000Z"])
        with m.patch.object(lc, "run_ps", return_value=text):
            sets = lc.read_snapshots()
        self.assertEqual(list(sets), ["base"])


class RestoreAndDeleteTests(HostCase):
    def sets(self):
        return lc.snapshot_sets(rows(*full_set("good")))

    def test_restore_needs_the_name_typed_back(self):
        rc, _ = self.quiet(lc.restore_snapshot, "good", input_fn=lambda _: "yes", facts=facts(), sets=self.sets())
        self.assertEqual((rc, self.host.commands), (1, []))

    def test_confirmed_restore_powers_off_running_vms_then_restores_every_vm(self):
        f = facts({ROUTER: "Running", DC: "Running"})
        rc, _ = self.quiet(lc.restore_snapshot, "good", input_fn=lambda _: "good", facts=f, sets=self.sets())
        self.assertEqual(rc, 0)
        cmds = self.host.commands
        stops, restores = [c for c in cmds if "Stop-VM" in c], [c for c in cmds if "Restore-VMSnapshot" in c]
        self.assertEqual(len(stops), 2)
        self.assertTrue(all("-TurnOff" in c for c in stops))
        self.assertEqual(len(restores), 3)
        self.assertLess(max(cmds.index(c) for c in stops), min(cmds.index(c) for c in restores))
        self.assertTrue(all("'hvlab:acme:good'" in c for c in restores))

    def test_yes_flag_skips_the_question(self):
        rc, _ = self.quiet(lc.restore_snapshot, "good", assume_yes=True, input_fn=lambda _: "never", facts=facts(), sets=self.sets())
        self.assertEqual(rc, 0)

    def test_restore_refuses_unknown_incomplete_and_foreign(self):
        for name, sets, f in (("nope", self.sets(), facts()),
                              ("half", lc.snapshot_sets(rows((ROUTER, f"{lc.prefix()}half"))), facts()),
                              ("good", self.sets(), facts(owned={DC: False}))):
            rc, _ = self.quiet(lc.restore_snapshot, name, assume_yes=True, facts=f, sets=sets)
            self.assertEqual(rc, 1, name)
        self.assertEqual(self.host.commands, [])

    def test_restore_dry_run_changes_nothing(self):
        rc, _ = self.quiet(lc.restore_snapshot, "good", dry_run=True, facts=facts({DC: "Running"}), sets=self.sets())
        self.assertEqual((rc, self.host.commands), (0, []))

    def test_delete_confirmed_cancelled_and_unknown(self):
        rc, _ = self.quiet(lc.delete_snapshot, "good", input_fn=lambda _: "no", sets=self.sets())
        self.assertEqual((rc, self.host.commands), (1, []))
        rc, _ = self.quiet(lc.delete_snapshot, "good", input_fn=lambda _: "good", sets=self.sets())
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.host.commands), 3)
        self.assertTrue(all("Remove-VMSnapshot" in c and "'hvlab:acme:good'" in c for c in self.host.commands))
        rc, _ = self.quiet(lc.delete_snapshot, "ghost", assume_yes=True, sets=self.sets())
        self.assertEqual(rc, 1)


class CommandLineTests(unittest.TestCase):
    def test_commands_exist_and_parse(self):
        import main
        for cmd in ("start", "stop", "snapshot", "snapshots", "restore", "snapshot-delete"):
            self.assertIn(cmd, main.DISPATCH)
        p = main.build_parser()
        a = p.parse_args(["snapshot", "baseline", "--dry-run"])
        self.assertEqual((a.command, a.name, a.dry_run), ("snapshot", "baseline", True))
        a = p.parse_args(["stop", "--force"])
        self.assertTrue(a.force)
        a = p.parse_args(["start", "--no-wait", "--ram-headroom-gb", "4"])
        self.assertEqual((a.no_wait, a.ram_headroom_gb), (True, 4))

    def test_snapshot_without_a_name_explains_itself(self):
        import main
        with self.assertRaises(lc.LifecycleError) as ctx:
            main.cmd_snapshot(main.build_parser().parse_args(["snapshot"]))
        self.assertIn("snapshot baseline", str(ctx.exception))

    def test_the_lab_vm_names_come_from_the_config(self):
        self.assertEqual(lc.start_order(), [cl.get_router_name(), cl.get_dc_name(), cl.get_workstation_name()])


if __name__ == "__main__":
    unittest.main()
