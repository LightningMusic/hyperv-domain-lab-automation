"""
Offline tests of how the tool gets Windows Setup running (core/hyperv_manager._boot_installer).

Seen live: Hyper-V's management service stalled for minutes on a busy host, the "press any key to boot
from DVD" window passed unanswered, and the VM sat on Hyper-V's "The boot loader failed" screen,
idle, for 20 minutes while the build waited for it.  The tool now checks that Setup is writing to the
disk and, if not, power-cycles the (OS-less) VM and tries again.
"""
import threading
import unittest
import unittest.mock as m

import config_loader as cl
import core.hyperv_manager as hv
from core import ownership

VM = cl.get_router_name()
MB = 1024 * 1024


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Scenario:
    """A fake VM whose system disk starts growing only once the boot key has been answered (or never)."""
    def __init__(self, answered_on_attempt):
        self.answered_on = answered_on_attempt           # 1, 2, 3 ... or None (never)
        self.presses = 0
        self.restarts = 0
        self.disk = 4 * MB
        self.clock = Clock()

    def press(self, name):
        self.presses += 1

    def restart(self, name):
        self.restarts += 1
        self.disk = 4 * MB                                # a fresh power cycle; Setup has not written anything yet

    def disk_bytes(self, name):
        if self.answered_on is not None and self.presses >= self.answered_on:
            self.disk += 40 * MB                           # Setup is applying the image
        return self.disk

    def run(self, **kw):
        return hv._boot_installer(VM, disk_bytes=self.disk_bytes, press=self.press, restart=self.restart,
                                  sleep=self.clock.sleep, now=self.clock.now, **kw)


class BootInstallerTests(unittest.TestCase):
    def test_a_normal_boot_presses_once_and_never_restarts(self):
        s = Scenario(answered_on_attempt=1)
        s.run()
        self.assertEqual((s.presses, s.restarts), (1, 0))

    def test_a_missed_prompt_is_retried_by_power_cycling_the_vm(self):
        s = Scenario(answered_on_attempt=2)
        s.run()
        self.assertEqual((s.presses, s.restarts), (2, 1))

    def test_it_gives_up_after_three_attempts_with_advice(self):
        s = Scenario(answered_on_attempt=None)
        with self.assertRaises(RuntimeError) as cm:
            s.run()
        self.assertEqual((s.presses, s.restarts), (3, 2), "no pointless power cycle after the last attempt")
        self.assertIn("boot loader failed", str(cm.exception))
        self.assertIn("3 attempts", str(cm.exception))

    def test_it_waits_a_realistic_time_before_judging(self):
        # WinPE needs a minute or two to boot on a busy host; the first verdict is not instant
        s = Scenario(answered_on_attempt=None)
        with self.assertRaises(RuntimeError):
            s.run()
        self.assertGreaterEqual(s.clock.t, 3 * 420 - 15)

    def test_growth_is_measured_from_the_disk_size_at_the_time_of_the_press(self):
        # a resumed build whose disk is already large must not be mistaken for "Setup is running"
        s = Scenario(answered_on_attempt=None)
        s.disk = 9 * 1024 * MB
        with self.assertRaises(RuntimeError):
            s.run(attempts=2, wait_seconds=60)
        self.assertEqual(s.restarts, 1)

    def test_only_our_own_vms_are_ever_power_cycled(self):
        with self.assertRaises(ownership.OwnershipError):
            hv._boot_installer("SomeoneElsesVM", disk_bytes=lambda n: 0, press=lambda n: None, restart=lambda n: None)

    def test_the_real_restart_is_a_power_cycle_of_that_vm_only(self):
        commands = []
        with m.patch.object(hv, "run_ps", side_effect=lambda c, **k: commands.append(c)), \
             m.patch.object(hv, "_send_boot_keypress"):
            s = Scenario(answered_on_attempt=None)
            with self.assertRaises(RuntimeError):
                hv._boot_installer(VM, attempts=2, wait_seconds=30, disk_bytes=s.disk_bytes,
                                   sleep=s.clock.sleep, now=s.clock.now)
        (cmd,) = commands
        self.assertIn(f'Stop-VM -Name "{VM}" -TurnOff -Force', cmd)
        self.assertIn(f'Start-VM -Name "{VM}"', cmd)

    def test_disk_size_is_read_from_the_vms_own_first_disk(self):
        with m.patch.object(hv, "run_ps", return_value="12345\n") as run:
            self.assertEqual(hv._system_disk_bytes(VM), 12345)
        self.assertIn(f'Get-VMHardDiskDrive -VMName "{VM}"', run.call_args.args[0])


class BootKeyTests(unittest.TestCase):
    def test_the_key_is_enter_not_space(self):
        # Seen live: Space answers 'press any key' but CANCELS the Windows Boot Manager menu's auto-select
        # timer, leaving "Windows Setup [EMS Enabled]" waiting for Enter forever.  Enter does both jobs.
        script = hv.render("host/boot_keypress", vm_name=VM, seconds=20)
        self.assertIn("keyCode = [uint32]13", script)
        self.assertNotIn("[uint32]32", script)
        self.assertIn(f"ElementName='{VM}'", script)


class StartAllVmsTests(unittest.TestCase):
    def test_vms_are_started_together_not_one_after_another(self):
        # each start may wait minutes for its installer; three in a row would triple the build's start-up
        inside, peak, lock = [0], [0], threading.Lock()
        barrier = threading.Barrier(3, timeout=10)

        def start_vm(name, first_boot=False):
            with lock:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            barrier.wait()                                   # all three must be in start_vm at the same moment
            with lock:
                inside[0] -= 1
        with m.patch.object(hv, "start_vm", side_effect=start_vm):
            hv.start_all_vms()
        self.assertEqual(peak[0], 3)

    def test_failures_are_collected_and_named_not_swallowed(self):
        def start_vm(name, first_boot=False):
            if name == hv.DC_VM:
                raise RuntimeError("Setup did not start")
        with m.patch.object(hv, "start_vm", side_effect=start_vm) as sv:
            with self.assertRaises(RuntimeError) as cm:
                hv.start_all_vms()
        self.assertEqual(sv.call_count, 3, "the others are still started")
        self.assertIn(hv.DC_VM, str(cm.exception))
        self.assertIn("Setup did not start", str(cm.exception))

    def test_a_named_subset_only(self):
        with m.patch.object(hv, "start_vm") as sv:
            hv.start_all_vms(names=[hv.ROUTER_VM])
        sv.assert_called_once_with(hv.ROUTER_VM, first_boot=True)


if __name__ == "__main__":
    unittest.main()
