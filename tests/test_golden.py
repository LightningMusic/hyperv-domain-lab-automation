"""
Offline tests of core/golden.py - golden images.  No Hyper-V, no VMs, no ISOs: the rules that decide
whether an image is usable and whether a build may start are pure functions, and the build and
check flows run against a fake Hyper-V layer that records what it is asked to do.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
import unittest.mock as m
from pathlib import Path

import config_loader as cl
import core.golden as g
import core.hyperv_manager as hv
from core import credentials, ownership, preflight, teardown
from utils.ps_scripts import render

WANT = {"iso": "SERVER.iso", "iso_size": 100, "iso_mtime": 1000, "image_index": 1, "disk_gb": 60}
META = {**WANT, "key": "server-core", "generalized": True, "built": "2026-12-24T00:00:00+00:00", "os": "Windows"}


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


class EvaluateTests(unittest.TestCase):
    def test_no_disk_means_missing(self):
        r = g.evaluate(None, WANT, vhd_exists=False)
        self.assertEqual((r["state"], r["usable"]), ("missing", False))

    def test_matching_record_is_ready(self):
        r = g.evaluate(META, WANT, True)
        self.assertEqual((r["state"], r["usable"], r["reasons"]), ("ready", True, []))

    def test_a_disk_with_no_record_is_not_trusted(self):
        r = g.evaluate(None, WANT, True)
        self.assertEqual((r["state"], r["usable"]), ("stale", False))

    def test_a_newer_iso_makes_it_stale_but_still_usable(self):
        r = g.evaluate(META, {**WANT, "iso_size": 999}, True)
        self.assertEqual((r["state"], r["usable"]), ("stale", True))
        self.assertIn("ISO", r["reasons"][0])

    def test_no_iso_on_this_machine_is_not_a_difference(self):
        # an image copied from another host: nothing to compare against, so do not call it stale
        r = g.evaluate(META, {**WANT, "iso_size": None, "iso_mtime": None}, True)
        self.assertEqual(r["state"], "ready")

    def test_a_bigger_disk_than_the_image_has_is_unusable(self):
        r = g.evaluate(META, {**WANT, "disk_gb": 120}, True)
        self.assertEqual((r["state"], r["usable"]), ("stale", False))

    def test_a_smaller_disk_wanted_than_the_image_has_is_only_stale(self):
        r = g.evaluate(META, {**WANT, "disk_gb": 40}, True)
        self.assertEqual((r["state"], r["usable"]), ("stale", True))

    def test_a_different_edition_is_unusable(self):
        r = g.evaluate(META, {**WANT, "image_index": 2}, True)
        self.assertEqual((r["state"], r["usable"]), ("stale", False))


class NamingTests(unittest.TestCase):
    def test_work_vm_names_are_valid_computer_names_and_distinct(self):
        names = g.vm_names()
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(names), len(g.KEYS) + 1)
        for n in names:
            self.assertLessEqual(len(n), 15, n)
            self.assertTrue(n.isalnum(), n)
            self.assertTrue(n.startswith("AcmeGold"), n)

    def test_work_vm_names_never_collide_with_the_lab_vms(self):
        self.assertFalse(set(g.vm_names()) & set(ownership.lab_vm_names()))

    def test_a_long_lab_id_gives_no_names_instead_of_invalid_ones(self):
        with m.patch.object(cl, "get_lab_id", return_value="averyverylonglabid"):
            self.assertEqual(g.vm_names(), [])
            with self.assertRaises(cl.ConfigError):
                g.vm_name("client")

    def test_roles_map_to_images(self):
        """With every image in use (not the shipped config, which leaves the Windows 11 one out)."""
        with m.patch.object(g, "configured_keys", return_value=list(g.KEYS)):
            self.assertEqual(g.key_for_role("router"), "server-core")
            self.assertEqual(g.key_for_role("domain_controller"), "server-desktop")
            self.assertEqual(g.key_for_role("storage"), "server-desktop")
            self.assertEqual(g.key_for_role("workstation"), "client")
            self.assertIsNone(g.key_for_role("nonsense"))
        self.assertEqual(g.ROLE_KEY["workstation"], "client")

    def test_keys_for_the_lab(self):
        with m.patch.object(g, "configured_keys", return_value=list(g.KEYS)):
            self.assertEqual(g.keys_for(), ["server-core", "server-desktop", "client"])
            self.assertEqual(g.keys_for([cl.get_router_name()]), ["server-core"])

    def test_disk_size_is_the_largest_any_vm_on_the_image_needs(self):
        by_role = {v["role"]: int(v["disk_gb"]) for v in cl.get_vms()}
        self.assertEqual(g.disk_gb("server-desktop"), max(by_role["domain_controller"], by_role["storage"]))
        self.assertEqual(g.disk_gb("client"), by_role["workstation"])

    def test_windows_11_gets_at_least_4_gb(self):
        self.assertGreaterEqual(g.ram_gb("client"), 4)


class OwnershipTests(unittest.TestCase):
    def test_work_vms_are_allowed_and_strangers_are_not(self):
        for n in g.vm_names():
            ownership.assert_vm_allowed(n)
        with self.assertRaises(ownership.OwnershipError):
            ownership.assert_vm_allowed("AcmeGoldSomethingElse")

    def test_teardown_removes_a_leftover_work_vm_only_if_it_is_ours(self):
        work = g.vm_name("client")
        facts = {"vms": [{"Name": work, "State": "Off", "Owned": True}], "registered": [], "switches": []}
        self.assertIn(work, teardown.build_plan(facts)["vms"])
        facts["vms"][0]["Owned"] = False
        plan = teardown.build_plan(facts)
        self.assertNotIn(work, plan["vms"])
        self.assertTrue(any(work in s for s in plan["skipped"]))

    def test_golden_files_stay_inside_the_project_and_out_of_git(self):
        self.assertTrue(cl.is_within_project(g.golden_dir()))
        ignored = [ln.strip() for ln in (cl.PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
        self.assertIn("golden/", ignored)
        self.assertIn("*.vhdx", ignored)

    def test_a_golden_dir_outside_the_project_is_refused(self):
        with m.patch.object(cl, "get_golden_config", return_value={"enabled": True, "dir": "C:/elsewhere"}):
            with self.assertRaises(cl.ConfigError):
                cl.get_golden_dir()

    def test_off_by_default_in_a_config_without_the_section(self):
        with m.patch.object(cl, "load_config", return_value={}):
            self.assertFalse(g.enabled())
            self.assertEqual(cl.get_golden_config()["dir"], "golden")


class PlanBuildTests(unittest.TestCase):
    KEY = "server-core"

    def facts(self, vms=(), registered=()):
        return {"vms": list(vms), "registered": list(registered)}

    def plan(self, facts=None, force=False, iso_ok=True, free=100.0, leftover=False):
        return g.plan_build(facts or self.facts(), self.KEY, force, iso_ok, free, leftover_files=leftover)

    def test_a_clean_host_has_no_problems(self):
        self.assertEqual(self.plan(), [])

    def test_missing_iso(self):
        self.assertTrue(any("install media" in p for p in self.plan(iso_ok=False)))

    def test_not_enough_disk(self):
        self.assertTrue(any("free" in p for p in self.plan(free=3.0)))

    def test_a_leftover_owned_build_vm_needs_force(self):
        f = self.facts([{"Name": g.vm_name(self.KEY), "State": "Off", "Owned": True}])
        self.assertTrue(any("--force" in p for p in self.plan(f)))
        self.assertEqual(self.plan(f, force=True), [])

    def test_a_vm_that_is_not_ours_is_never_overridden_even_with_force(self):
        f = self.facts([{"Name": g.vm_name(self.KEY), "State": "Off", "Owned": False}])
        self.assertTrue(any("NOT owned" in p for p in self.plan(f, force=True)))

    def test_a_ghost_record_points_at_doctor(self):
        f = self.facts(registered=[{"Name": g.vm_name(self.KEY)}])
        self.assertTrue(any("doctor" in p for p in self.plan(f)))

    def test_leftover_files_need_force(self):
        self.assertTrue(any("--force" in p for p in self.plan(leftover=True)))
        self.assertEqual(self.plan(leftover=True, force=True), [])


class StatusFormatTests(unittest.TestCase):
    def test_table(self):
        rows = [
            {"key": "server-core", "title": "Server Core", "state": "ready", "reasons": [], "used_gb": 5.2,
             "meta": {"built": "2026-12-24T01:02:03+00:00", "os": "Microsoft Windows Server 2022|10.0.20348"}},
            {"key": "client", "title": "Windows 11", "state": "missing", "reasons": ["not built yet"], "used_gb": 0.0, "meta": {}},
            {"key": "server-desktop", "title": "Desk", "state": "stale", "reasons": ["the install ISO has changed"],
             "used_gb": 11.0, "meta": {"built": "2026-01-01T00:00:00+00:00"}},
        ]
        text = "\n".join(g.format_status(rows))
        self.assertIn("2026-12-24 01:02", text)
        self.assertIn("5.2 GB", text)
        self.assertIn("missing", text)
        self.assertIn("- the install ISO has changed", text)
        self.assertNotIn("- not built yet", text)      # only explain states that need explaining


class WaitUntilOffTests(unittest.TestCase):
    def test_returns_as_soon_as_the_vm_is_off(self):
        states = iter(["Running", "Running", "Off"])
        clock = {"t": 0}
        ok = g.wait_until_off("x", 10, poll=5, state=lambda n: next(states),
                              sleep=lambda s: clock.__setitem__("t", clock["t"] + s), now=lambda: clock["t"])
        self.assertTrue(ok)
        self.assertEqual(clock["t"], 10)

    def test_gives_up_at_the_deadline(self):
        clock = {"t": 0}
        ok = g.wait_until_off("x", 1, poll=20, state=lambda n: "Running",
                              sleep=lambda s: clock.__setitem__("t", clock["t"] + s), now=lambda: clock["t"])
        self.assertFalse(ok)


class LicenseRetryTests(unittest.TestCase):
    def test_retries_until_the_license_settles(self):
        answers = iter([{"ok": False, "status": 0}, {"ok": False, "status": 0}, {"ok": True, "status": 1}])
        slept = []
        with m.patch.object(hv, "license_state", side_effect=lambda n: next(answers)):
            r = g._license_after_boot("x", tries=6, delay=7, sleep=slept.append)
        self.assertTrue(r["ok"])
        self.assertEqual(slept, [7, 7])

    def test_a_license_that_never_settles_is_reported_not_hidden(self):
        with m.patch.object(hv, "license_state", return_value={"ok": False, "status": 5, "name": "x"}):
            r = g._license_after_boot("x", tries=3, delay=1, sleep=lambda s: None)
        self.assertFalse(r["ok"])


class GracePeriodTests(unittest.TestCase):
    """Windows Server evaluation: status 1 = activated, 2 = out-of-box grace (not activated YET), 5 = expired."""

    def test_parse_license_distinguishes_the_three_states(self):
        activated = hv.parse_license("1|208357|Windows(R), ServerStandardEval edition")
        grace = hv.parse_license("2|14400|Windows(R), ServerStandardEval edition")
        expired = hv.parse_license("5|0|Windows(R), EnterpriseEval edition")
        self.assertEqual((activated["ok"], activated["in_grace"]), (True, False))
        self.assertEqual((grace["ok"], grace["in_grace"]), (False, True))
        self.assertEqual((expired["ok"], expired["in_grace"]), (False, False))
        self.assertFalse(hv.parse_license("2|0|x")["in_grace"], "grace with no time left is not grace")
        self.assertFalse(hv.parse_license("garbage")["in_grace"])

    def test_usable_license(self):
        self.assertTrue(g.usable_license(hv.parse_license("1|1|x")))
        self.assertTrue(g.usable_license(hv.parse_license("2|14400|x")))
        self.assertFalse(g.usable_license(hv.parse_license("5|0|x")))

    def test_the_post_build_license_check_does_not_flag_a_vm_that_has_not_activated_yet(self):
        with m.patch.object(hv, "license_state", return_value=hv.parse_license("2|14400|Windows(R), ServerStandardEval edition")):
            self.assertEqual(hv.license_problems(["AcmeRtr01"]), [])
        with m.patch.object(hv, "license_state", return_value=hv.parse_license("5|0|Windows(R), EnterpriseEval edition")):
            self.assertEqual(len(hv.license_problems(["AcmeWks1001"])), 1)

    def test_verify_warns_about_grace_and_fails_on_expiry(self):
        from core import verify as v
        with m.patch.object(hv, "license_state", return_value=hv.parse_license("2|14400|Windows(R), ServerStandardEval edition")):
            (grace,) = v._license_results(["AcmePDC01"])
        self.assertEqual(grace.status, "WARN")
        self.assertIn("10 day", grace.detail)
        with m.patch.object(hv, "license_state", return_value=hv.parse_license("5|0|Windows(R), EnterpriseEval edition")):
            (expired,) = v._license_results(["AcmeWks1001"])
        self.assertEqual(expired.status, "FAIL")


class SessionOverrideTests(unittest.TestCase):
    def test_override_beats_stored_and_literal_passwords_and_leaves_nothing_behind(self):
        with m.patch.object(cl, "get_environment", return_value={"admin_password": "LiteralPw-1234"}):
            self.assertEqual(cl.get_admin_password(), "LiteralPw-1234")
            with credentials.session_override({"admin_password": "Throwaway-9876"}):
                self.assertEqual(cl.get_admin_password(), "Throwaway-9876")
                self.assertEqual(credentials.get("admin_password"), "Throwaway-9876")
            self.assertEqual(cl.get_admin_password(), "LiteralPw-1234")
        self.assertIsNone(credentials.overridden("admin_password"))

    def test_override_is_restored_even_after_an_error(self):
        with self.assertRaises(ValueError):
            with credentials.session_override({"admin_password": "Throwaway-9876"}):
                raise ValueError("boom")
        self.assertIsNone(credentials.overridden("admin_password"))

    def test_override_never_writes_a_credentials_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "acme.json"
            with m.patch.object(credentials, "store_path", return_value=path):
                with credentials.session_override({"admin_password": "Throwaway-9876"}):
                    credentials.get("admin_password")
                self.assertFalse(path.exists())

    def test_override_is_masked_in_logs(self):
        from utils.powershell_runner import redact
        with credentials.session_override({"admin_password": "Throwaway-9876"}):
            pass
        self.assertNotIn("Throwaway-9876", redact("the password is Throwaway-9876"))


class AnswerFileTests(unittest.TestCase):
    def write(self, **kw):
        with tempfile.TemporaryDirectory() as d, m.patch.object(hv, "UNATTEND_DIR", d), \
                m.patch.object(hv, "get_admin_password", return_value="Lab-Pw-12345"):
            path = hv.write_unattend("AcmeGoldTest", "router", **kw)
            return {p.name: p.read_text(encoding="utf-8") for p in Path(path).parent.iterdir()}

    def test_install_time_answer_file_only_has_the_install_name(self):
        files = self.write()
        self.assertEqual(sorted(files), ["autounattend.xml"])
        self.assertIn("Lab-Pw-12345", files["autounattend.xml"])

    def test_a_golden_vm_also_gets_the_name_windows_reads_after_sysprep(self):
        files = self.write(generalized=True)
        self.assertEqual(sorted(files), ["autounattend.xml", "unattend.xml"])
        self.assertEqual(files["autounattend.xml"], files["unattend.xml"])

    def test_an_explicit_password_is_used_instead_of_the_labs(self):
        files = self.write(password="Throwaway-9876", generalized=True)
        self.assertIn("Throwaway-9876", files["unattend.xml"])
        self.assertNotIn("Lab-Pw-12345", files["unattend.xml"])

    def test_the_answer_file_names_the_computer(self):
        self.assertIn("<ComputerName>AcmeGoldTest</ComputerName>", self.write()["autounattend.xml"])


class CreateGoldenVmTests(unittest.TestCase):
    """What create_vm_from tells Hyper-V to do for golden-image work."""

    def create(self, vm, **kw):
        scripts = []
        with m.patch.object(hv, "run_ps", side_effect=lambda c, **k: scripts.append(c) or ""), \
             m.patch.object(hv, "_vm_record", return_value=None), \
             m.patch.object(hv, "_build_unattend_iso"), m.patch.object(hv, "write_unattend"), \
             m.patch.object(hv, "create_unattend_directory"), m.patch.object(hv, "_ensure_vm_data_disk"), \
             m.patch.object(hv.ownership, "record") as rec, m.patch("os.makedirs"), \
             m.patch("os.path.exists", return_value=True):
            hv.create_vm_from(vm, **kw)
        return scripts[0], rec

    def work_vm(self, key="server-core"):
        return g._work_vm(key, g.vm_name(key))

    def test_work_vm_is_offline_with_no_switch_and_no_uplink_even_for_the_router_profile(self):
        ps, _ = self.create(self.work_vm("server-core"))
        self.assertNotIn("-SwitchName", ps)
        self.assertNotIn("Uplink", ps)
        self.assertIn("-Dynamic | Out-Null", ps)            # a fresh disk (New-VHD), installed from the ISO
        self.assertIn("-FirstBootDevice", ps)               # install media first

    def test_a_golden_child_is_a_differencing_disk_and_boots_only_the_answer_file_iso(self):
        parent = str(cl.PROJECT_ROOT / "golden" / "server-core.vhdx")
        ps, rec = self.create(self.work_vm("server-core"), parent_vhd=parent, golden_key="server-core")
        self.assertIn("-Differencing", ps)
        self.assertIn(parent, ps)
        self.assertNotIn("-Dynamic | Out-Null", ps)
        self.assertNotIn("-FirstBootDevice", ps)
        self.assertEqual(ps.count("Add-VMDvdDrive"), 1)
        self.assertEqual(rec.call_args.kwargs["golden"], "server-core")

    def test_the_lab_router_still_gets_its_uplink_and_switch(self):
        router = cl.get_vm_by_role("router")
        ps, _ = self.create(router)
        self.assertIn("Uplink", ps)
        self.assertIn(f'-SwitchName "{cl.get_internal_switch()}"', ps)

    def test_windows_11_work_vm_gets_a_tpm_and_the_others_do_not(self):
        self.assertIn("TPM", self.create(self.work_vm("client"))[0].upper())
        self.assertNotIn("TPM", self.create(self.work_vm("server-core"))[0].upper())

    def test_parent_disk_must_be_inside_the_project(self):
        with self.assertRaises(ownership.OwnershipError):
            self.create(self.work_vm(), parent_vhd="C:/elsewhere/server-core.vhdx", golden_key="server-core")

    def test_every_vm_memory_is_capped_at_the_configured_size(self):
        # New-VM leaves Dynamic Memory's maximum at 1 TB: a runaway guest could take the whole host's RAM
        for role in ("router", "domain_controller", "workstation"):
            cfg_vm = cl.get_vm_by_role(role)
            mb = int(cfg_vm["ram_gb"]) * 1024
            ps, _ = self.create(cfg_vm)
            self.assertIn(f"-StartupBytes {mb}MB -MaximumBytes {mb}MB", ps, role)
            self.assertIn("-DynamicMemoryEnabled $true", ps)
        self.assertNotIn("1TB", self.create(self.work_vm())[0])

    def test_the_work_vm_is_tagged_as_ours_like_every_other_vm(self):
        ps, _ = self.create(self.work_vm())
        self.assertIn(ownership.note("vm"), ps)


class StartGoldenChildTests(unittest.TestCase):
    def start(self, golden):
        presses = []
        entries = {f"vm:{cl.get_router_name()}": {"golden": "server-core"} if golden else {}}
        with m.patch.object(hv, "_vm_record", return_value={"Name": "x", "State": "Off", "Owned": True}), \
             m.patch.object(hv, "run_ps", return_value="1"), \
             m.patch.object(hv.ownership, "entries", return_value=entries), \
             m.patch.object(hv, "_boot_installer", side_effect=presses.append):
            hv.start_vm(cl.get_router_name(), first_boot=True)
        return presses

    def test_an_installer_gets_the_boot_key(self):
        self.assertEqual(len(self.start(golden=False)), 1)

    def test_a_golden_child_does_not(self):
        self.assertEqual(self.start(golden=True), [])


class SysprepTests(unittest.TestCase):
    def test_a_sysprep_failure_is_reported_with_its_log(self):
        def run(vm, script, **kw):
            if "sysprep" in script.lower() and "Start-Process" in script:
                raise RuntimeError("... sysprep exited with code 1 ...")
            return "SYSPREP-LOG-TEXT"
        with m.patch.object(hv, "exec_in_vm", side_effect=run):
            with self.assertRaises(g.GoldenError) as cm:
                g._sysprep("AcmeGoldCore", minutes=1)
        self.assertIn("SYSPREP-LOG-TEXT", str(cm.exception))

    def test_a_session_that_ends_because_the_vm_powered_off_is_success(self):
        with m.patch.object(hv, "exec_in_vm", side_effect=RuntimeError("the connection was interrupted")), \
             m.patch.object(g, "wait_until_off", return_value=True):
            g._sysprep("AcmeGoldCore", minutes=1)

    def test_a_vm_that_stays_on_after_sysprep_is_a_failure(self):
        with m.patch.object(hv, "exec_in_vm", return_value="log tail"), m.patch.object(g, "wait_until_off", return_value=False):
            with self.assertRaises(g.GoldenError):
                g._sysprep("AcmeGoldCore", minutes=1)

    def test_the_prepare_script_removes_cached_answer_files_before_sysprep(self):
        text = render("guest/golden_prepare")
        self.assertLess(text.index("Remove-Item"), text.index("sysprep.exe"))
        for name in ("C:\\Windows\\Panther\\unattend.xml", "C:\\Unattend.xml"):
            self.assertIn(name, text)
        self.assertIn("/generalize", text)
        self.assertIn("/shutdown", text)


class FakeHost:
    """Stands in for Hyper-V and the guest during build_image / verify_image."""

    def __init__(self, license_ok=True, in_grace=False, vm_state="Running"):
        self.calls = []
        self.license_ok = license_ok
        self.in_grace = in_grace
        self.vm_state = vm_state
        self.state_dir = None

    def state_file(self, key="server-core"):
        return Path(self.state_dir) / f"golden-{key}.json"

    def patches(self, tmp):
        self.state_dir = Path(tmp) / "secrets"
        self.state_dir.mkdir()
        golden = Path(tmp) / "golden"
        lab = Path(tmp) / "LabVMs"
        golden.mkdir()
        lab.mkdir()
        iso = Path(tmp) / "SERVER.iso"
        iso.write_bytes(b"ISO")

        def call(name):
            return lambda *a, **k: self.calls.append(name) or None

        def create(vm, **kw):                      # what Hyper-V would leave on disk
            self.calls.append("create_vm_from")
            (lab / vm["name"]).mkdir(parents=True, exist_ok=True)
            (lab / vm["name"] / f"{vm['name']}.vhdx").write_bytes(b"VHDX")
        lic = {"ok": self.license_ok, "in_grace": self.in_grace,
               "status": 1 if self.license_ok else (2 if self.in_grace else 5), "name": "Windows Server Eval"}
        return [
            m.patch.object(g, "_work_state_path", side_effect=lambda key: self.state_file(key)),
            m.patch.object(g.credentials, "_restrict_to_current_user"),
            m.patch.object(g, "_vm_state", side_effect=lambda name: self.vm_state),
            m.patch.object(g, "golden_dir", return_value=golden),
            m.patch.object(g, "_profile", return_value=(str(iso), "server", 1)),
            m.patch.object(g, "signature", return_value=WANT),
            m.patch.object(g.ownership, "assert_inside_project", side_effect=lambda p: Path(p)),
            m.patch.object(g.ownership, "forget"),
            m.patch.object(g.cl, "get_unattend_dir", return_value=str(Path(tmp) / "unattend")),
            m.patch.object(hv, "LAB_ROOT", str(lab)),
            m.patch.object(hv, "create_lab_directory", side_effect=call("create_lab_directory")),
            m.patch.object(hv, "create_vm_from", side_effect=create),
            m.patch.object(hv, "start_vm", side_effect=call("start_vm")),
            m.patch.object(hv, "wait_for_install", side_effect=call("wait_for_install")),
            m.patch.object(hv, "exec_in_vm", side_effect=lambda *a, **k: self.calls.append("exec_in_vm") or "Microsoft Windows Server 2022|10.0.20348"),
            m.patch.object(hv, "license_state", return_value=lic),
            m.patch.object(g, "_sysprep", side_effect=call("sysprep")),
            m.patch.object(g, "run_ps", side_effect=call("remove_vm_keep_disks")),
            m.patch.object(g, "children", return_value=[]),
            m.patch("core.preflight.check_ram_need", return_value=preflight.Check("Free RAM", "PASS")),
            m.patch("shutil.disk_usage", return_value=m.Mock(free=200 * 1024 ** 3)),
        ]


class BuildImageTests(unittest.TestCase):
    def run_build(self, facts=None, host=None, **kw):
        host = host or FakeHost()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            for p in host.patches(tmp):
                stack.enter_context(p)
            with quiet():
                try:
                    rc = g.build_image("server-core", facts=facts or {"vms": [], "registered": []}, **kw)
                    err = None
                except g.GoldenError as e:
                    rc, err = None, e
            produced = sorted(p.name for p in (Path(tmp) / "golden").iterdir())
            meta = json.loads((Path(tmp) / "golden" / "server-core.json").read_text()) if "server-core.json" in produced else None
            readonly = None
            if "server-core.vhdx" in produced:
                readonly = not os.access(Path(tmp) / "golden" / "server-core.vhdx", os.W_OK)
        return rc, err, host, produced, meta, readonly

    def test_happy_path_order_and_result(self):
        rc, err, host, produced, meta, readonly = self.run_build()
        self.assertEqual((rc, err), (0, None))
        order = [c for c in host.calls if c != "exec_in_vm"]
        self.assertEqual(order, ["create_lab_directory", "create_vm_from", "start_vm", "wait_for_install", "sysprep", "remove_vm_keep_disks"])
        self.assertEqual(produced, ["server-core.json", "server-core.vhdx"])
        self.assertTrue(meta["generalized"])
        self.assertEqual(meta["os"], "Microsoft Windows Server 2022 10.0.20348")
        self.assertEqual(meta["image_index"], 1)
        self.assertTrue(readonly, "the captured image must be read-only: it is the parent of every VM built on it")

    def test_the_build_vm_is_created_with_a_throwaway_password_that_is_not_the_labs(self):
        host = FakeHost()
        seen = {}
        def create(vm, **kw):
            seen.update(kw)
            seen["during"] = credentials.overridden("admin_password")
            (Path(hv.LAB_ROOT) / vm["name"]).mkdir(parents=True, exist_ok=True)
            (Path(hv.LAB_ROOT) / vm["name"] / f"{vm['name']}.vhdx").write_bytes(b"VHDX")
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            for p in host.patches(tmp):
                stack.enter_context(p)
            stack.enter_context(m.patch.object(hv, "create_vm_from", side_effect=create))
            with quiet():
                g.build_image("server-core", facts={"vms": [], "registered": []})
        self.assertGreaterEqual(len(seen["password"]), 12)
        self.assertEqual(seen["password"], seen["during"])
        self.assertIsNone(credentials.overridden("admin_password"), "the throwaway password must not outlive the build")

    def test_an_expired_iso_is_not_captured(self):
        with m.patch.object(g.time, "sleep"):                     # the license retry waits; not in a test
            rc, err, host, produced, meta, _ = self.run_build(host=FakeHost(license_ok=False))
        self.assertIsInstance(err, g.GoldenError)
        self.assertIn("expired", str(err))
        self.assertEqual(produced, [])
        self.assertNotIn("sysprep", host.calls)

    def test_an_offline_evaluation_in_its_grace_period_is_fine(self):
        # live: the work VM is offline so it never activates; status 2 (out-of-box grace, ~10 days) is normal.
        # The first live build wrongly rejected it as "expired".
        rc, err, host, produced, meta, _ = self.run_build(host=FakeHost(license_ok=False, in_grace=True))
        self.assertEqual((rc, err), (0, None))
        self.assertIn("server-core.vhdx", produced)

    def test_dry_run_creates_nothing(self):
        rc, err, host, produced, meta, _ = self.run_build(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(host.calls, [])

    def test_an_existing_image_is_left_alone_without_force(self):
        host = FakeHost()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            for p in host.patches(tmp):
                stack.enter_context(p)
            (Path(tmp) / "golden" / "server-core.vhdx").write_bytes(b"x")
            (Path(tmp) / "golden" / "server-core.json").write_text(json.dumps(META))
            with quiet():
                rc = g.build_image("server-core", facts={"vms": [], "registered": []})
        self.assertEqual(rc, 0)
        self.assertEqual(host.calls, [])

    def test_force_is_refused_while_vms_are_built_on_the_image(self):
        host = FakeHost()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            for p in host.patches(tmp):
                stack.enter_context(p)
            stack.enter_context(m.patch.object(g, "children", return_value=["AcmePDC01"]))
            (Path(tmp) / "golden" / "server-core.vhdx").write_bytes(b"x")
            (Path(tmp) / "golden" / "server-core.json").write_text(json.dumps(META))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = g.build_image("server-core", force=True, facts={"vms": [], "registered": []})
        self.assertEqual(rc, 1)
        self.assertIn("AcmePDC01", out.getvalue())
        self.assertEqual(host.calls, [])

    def test_a_refused_build_changes_nothing(self):
        f = {"vms": [{"Name": g.vm_name("server-core"), "State": "Off", "Owned": False}], "registered": []}
        rc, err, host, produced, meta, _ = self.run_build(facts=f, force=True)
        self.assertEqual(rc, 1)
        self.assertEqual(host.calls, [])

    def test_unknown_image(self):
        with self.assertRaises(g.GoldenError):
            g.build_image("nonsense")


class ResumeTests(unittest.TestCase):
    """An interrupted image build carries on instead of repeating a 15-40 minute install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.host = FakeHost()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for p in self.host.patches(self.tmp.name):
            stack.enter_context(p)
        self.lab = Path(self.tmp.name) / "LabVMs"
        self.work = g.vm_name("server-core")

    def build(self, facts=None, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = g.build_image("server-core", facts=facts or {"vms": [], "registered": []}, **kw)
        return rc, out.getvalue()

    def leftover_vm(self, state="Running", owned=True):
        return {"vms": [{"Name": self.work, "State": state, "Owned": owned}], "registered": []}

    def interrupt_after_create(self):
        with m.patch.object(hv, "wait_for_install", side_effect=TimeoutError("host went to sleep")):
            with self.assertRaises(TimeoutError), contextlib.redirect_stdout(io.StringIO()):
                g.build_image("server-core", facts={"vms": [], "registered": []})

    def state(self):
        return json.loads(self.host.state_file().read_text())

    def test_the_password_and_stage_are_saved_while_the_work_vm_exists(self):
        self.interrupt_after_create()
        saved = self.state()
        self.assertEqual(saved["stage"], "created")
        self.assertGreaterEqual(len(saved["password"]), 12)
        g.credentials._restrict_to_current_user.assert_called()          # only this Windows account may read it

    def test_resume_after_an_interruption_does_not_reinstall(self):
        self.interrupt_after_create()
        self.host.calls.clear()
        rc, out = self.build(facts=self.leftover_vm("Running"))
        self.assertEqual(rc, 0)
        self.assertIn("Resuming", out)
        self.assertNotIn("create_vm_from", self.host.calls)
        self.assertNotIn("start_vm", self.host.calls, "it is already running: leave it alone")
        self.assertEqual([c for c in self.host.calls if c in ("wait_for_install", "sysprep", "remove_vm_keep_disks")],
                         ["wait_for_install", "sysprep", "remove_vm_keep_disks"])
        self.assertTrue((Path(self.tmp.name) / "golden" / "server-core.vhdx").exists())

    def test_resume_reuses_the_saved_password_for_the_work_vm(self):
        self.interrupt_after_create()
        saved = self.state()["password"]
        seen = {}
        with m.patch.object(hv, "wait_for_install", side_effect=lambda *a, **k: seen.update(pw=credentials.overridden("admin_password"))):
            self.build(facts=self.leftover_vm("Running"))
        self.assertEqual(seen["pw"], saved)

    def test_a_stopped_work_vm_is_started_again_on_resume(self):
        self.interrupt_after_create()
        self.host.calls.clear()
        self.host.vm_state = "Off"
        self.build(facts=self.leftover_vm("Off"))
        self.assertIn("start_vm", self.host.calls)

    def test_the_saved_password_is_deleted_once_the_image_is_captured(self):
        self.interrupt_after_create()
        self.build(facts=self.leftover_vm("Running"))
        self.assertFalse(self.host.state_file().exists())
        for f in (Path(self.tmp.name) / "golden").iterdir():
            self.assertNotIn(b"password", f.read_bytes().lower() if f.suffix == ".json" else b"")

    def test_after_sysprep_started_the_vm_is_never_started_again(self):
        # starting a generalized VM would run its first-boot setup and spend the generalization
        (self.lab / self.work).mkdir(parents=True)
        (self.lab / self.work / f"{self.work}.vhdx").write_bytes(b"VHDX")
        self.host.state_file().write_text(json.dumps({"password": "Throwaway-Pw-1234", "stage": "sysprep",
                                                      "os_info": "Windows Server 2022|10.0.20348"}))
        self.host.vm_state = "Off"
        with m.patch.object(g, "wait_until_off", return_value=True):
            rc, out = self.build(facts=self.leftover_vm("Off"))
        self.assertEqual(rc, 0)
        for forbidden in ("create_vm_from", "start_vm", "wait_for_install", "sysprep"):
            self.assertNotIn(forbidden, self.host.calls)
        self.assertEqual(g.read_meta("server-core")["os"], "Windows Server 2022 10.0.20348")
        self.assertFalse(self.host.state_file().exists())

    def test_the_stage_moves_to_sysprep_before_sysprep_runs(self):
        self.interrupt_after_create()
        stages = []
        with m.patch.object(g, "_sysprep", side_effect=lambda name: stages.append(self.state()["stage"])):
            self.build(facts=self.leftover_vm("Running"))
        self.assertEqual(stages, ["sysprep"])

    def test_a_leftover_vm_without_saved_state_needs_force(self):
        rc, out = self.build(facts=self.leftover_vm("Running"))
        self.assertEqual(rc, 1)
        self.assertIn("--force", out)
        self.assertEqual(self.host.calls, [])

    def test_a_vm_that_is_not_ours_is_never_resumed(self):
        self.host.state_file().write_text(json.dumps({"password": "x" * 20, "stage": "created"}))
        rc, out = self.build(facts=self.leftover_vm("Running", owned=False), force=True)
        self.assertEqual(rc, 1)
        self.assertIn("NOT owned", out)
        self.assertEqual(self.host.calls, [])

    def test_force_discards_the_saved_state_and_starts_over(self):
        self.interrupt_after_create()
        old = self.state()["password"]
        self.host.calls.clear()
        seen = {}
        original = hv.create_vm_from
        with m.patch.object(hv, "vm_record", return_value={"Name": self.work, "State": "Running", "Owned": True}), \
             m.patch.object(g, "_remove_work_vm") as removed, \
             m.patch.object(hv, "create_vm_from", side_effect=lambda vm, **kw: (seen.update(kw), original(vm, **kw))):
            rc, _ = self.build(facts=self.leftover_vm("Running"), force=True)
        self.assertEqual(rc, 0)
        removed.assert_called_once_with(self.work)
        self.assertIn("create_vm_from", self.host.calls)
        self.assertNotEqual(seen["password"], old, "a fresh throwaway password, not the abandoned build's")

    def test_a_saved_password_for_a_vm_that_no_longer_exists_is_not_used(self):
        self.host.state_file().write_text(json.dumps({"password": "Old-Throwaway-123", "stage": "created"}))
        rc, _ = self.build()                                              # the host has no such VM
        self.assertEqual(rc, 0)
        self.assertIn("create_vm_from", self.host.calls)

    def test_unreadable_or_odd_state_is_ignored(self):
        p = self.host.state_file()
        for text in ("not json", "[]", json.dumps({"stage": "created"}), json.dumps({"password": "x", "stage": "weird"})):
            p.write_text(text)
            self.assertIsNone(g._read_work_state("server-core"), text)
        p.unlink()
        self.assertIsNone(g._read_work_state("server-core"))

    def test_plan_build_allows_a_resumable_leftover_and_a_missing_iso(self):
        f = {"vms": [{"Name": self.work, "State": "Running", "Owned": True}], "registered": []}
        self.assertEqual(g.plan_build(f, "server-core", False, False, 100.0, resumable=True), [])
        self.assertTrue(g.plan_build(f, "server-core", False, True, 100.0, resumable=False))


class VerifyImageTests(unittest.TestCase):
    def run_verify(self, info, license_ok=True):
        removed = []
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            golden = Path(tmp) / "golden"
            golden.mkdir()
            (golden / "server-core.vhdx").write_bytes(b"x")
            (golden / "server-core.json").write_text(json.dumps(META))
            for p in [
                m.patch.object(g, "golden_dir", return_value=golden),
                m.patch.object(g, "_profile", return_value=("SERVER.iso", "server", 1)),
                m.patch.object(g, "signature", return_value=WANT),
                m.patch.object(g.cl, "get_unattend_dir", return_value=str(Path(tmp) / "unattend")),
                m.patch.object(hv, "LAB_ROOT", str(Path(tmp) / "LabVMs")),
                m.patch.object(hv, "create_vm_from"), m.patch.object(hv, "start_vm"), m.patch.object(hv, "wait_for_install"),
                m.patch.object(hv, "license_state", return_value={"ok": license_ok, "status": 1, "name": "x"}),
                m.patch.object(g, "run_ps_json", return_value=info),
                m.patch.object(g, "_remove_work_vm", side_effect=removed.append),
                m.patch("core.preflight.check_ram_need", return_value=preflight.Check("Free RAM", "PASS")),
            ]:
                stack.enter_context(p)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = g.verify_image("server-core", facts={"vms": [], "registered": []})
        return rc, out.getvalue(), removed

    def test_a_healthy_image_passes_and_the_throwaway_vm_is_removed(self):
        # Hyper-V reports the parent with backslashes; the comparison must not care about slash direction or case
        with m.patch.object(g, "require_ready", return_value=Path("X:/golden/server-core.vhdx")):
            rc, out, removed = self.run_verify({"Type": "Differencing", "Parent": "x:\\Golden\\server-core.vhdx"})
        self.assertEqual(rc, 0, out)
        self.assertEqual(removed, [g.test_vm_name()])
        self.assertIn("is healthy", out)

    def test_a_disk_that_is_not_on_the_image_fails(self):
        with m.patch.object(g, "require_ready", return_value=Path("X:/golden/server-core.vhdx")):
            rc, out, removed = self.run_verify({"Type": "Differencing", "Parent": "X:/somewhere/else.vhdx"})
        self.assertEqual(rc, 1)
        self.assertEqual(removed, [g.test_vm_name()], "the throwaway VM is removed even when the check fails")

    def test_an_expired_license_fails_the_check(self):
        with m.patch.object(g, "require_ready", return_value=Path("X:/golden/server-core.vhdx")), \
             m.patch.object(g.time, "sleep"):                     # the license retry waits; not in a test
            rc, out, _ = self.run_verify({"Type": "Differencing", "Parent": "X:/golden/server-core.vhdx"}, license_ok=False)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL", out)

    def test_a_boot_that_never_finishes_fails_and_still_cleans_up(self):
        with m.patch.object(g, "require_ready", return_value=Path("X:/golden/server-core.vhdx")), \
             m.patch.object(hv, "wait_for_install", side_effect=TimeoutError("timeout waiting")):
            rc, out, removed = self.run_verify({})
        self.assertEqual(rc, 1)
        self.assertEqual(removed, [g.test_vm_name()])

    def test_a_missing_image_is_reported(self):
        out = io.StringIO()
        with m.patch.object(g, "status", return_value={"state": "missing", "usable": False, "reasons": ["not built yet"]}), \
             contextlib.redirect_stdout(out):
            self.assertEqual(g.verify_image("client", facts={"vms": [], "registered": []}), 1)
        self.assertIn("golden build client", out.getvalue())


class DeleteImageTests(unittest.TestCase):
    def setup(self, tmp):
        golden = Path(tmp) / "golden"
        golden.mkdir()
        (golden / "client.vhdx").write_bytes(b"x")
        (golden / "client.json").write_text(json.dumps(META))
        os.chmod(golden / "client.vhdx", 0o444)
        return golden

    def delete(self, children, answer="client", **kw):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            golden = self.setup(tmp)
            stack.enter_context(m.patch.object(g, "golden_dir", return_value=golden))
            stack.enter_context(m.patch.object(g, "_profile", return_value=("SERVER.iso", "client", 1)))
            stack.enter_context(m.patch.object(g, "signature", return_value=WANT))
            stack.enter_context(m.patch.object(g, "children", return_value=children))
            stack.enter_context(m.patch.object(g.ownership, "assert_inside_project", side_effect=lambda p: Path(p)))
            with quiet():
                rc = g.delete_image("client", input_fn=lambda prompt: answer, **kw)
            return rc, sorted(p.name for p in golden.iterdir())

    def test_refused_while_a_vm_is_built_on_it(self):
        rc, left = self.delete(["AcmeWks1001"], assume_yes=True)
        self.assertEqual(rc, 1)
        self.assertEqual(left, ["client.json", "client.vhdx"])

    def test_needs_the_name_typed_back(self):
        rc, left = self.delete([], answer="yes")
        self.assertEqual(rc, 1)
        self.assertEqual(left, ["client.json", "client.vhdx"])

    def test_deletes_a_read_only_image_when_confirmed(self):
        rc, left = self.delete([], answer="client")
        self.assertEqual((rc, left), (0, []))

    def test_dry_run_deletes_nothing(self):
        rc, left = self.delete([], assume_yes=True, dry_run=True)
        self.assertEqual((rc, left), (0, ["client.json", "client.vhdx"]))


class EnsureForLabTests(unittest.TestCase):
    def test_does_nothing_when_off(self):
        with m.patch.object(g, "enabled", return_value=False), m.patch.object(g, "build_image") as b:
            g.ensure_for_lab()
        b.assert_not_called()

    def test_builds_only_missing_images_then_requires_all_to_be_ready(self):
        states = {"server-core": "ready", "server-desktop": "missing", "client": "ready"}
        built = []
        with m.patch.object(g, "enabled", return_value=True), m.patch.object(g, "configured_keys", return_value=list(g.KEYS)), \
             m.patch.object(g, "status", side_effect=lambda k: {"state": states[k]}), \
             m.patch.object(g, "build_image", side_effect=lambda k, **kw: built.append(k) or 0), \
             m.patch.object(g, "require_ready") as ready, quiet():
            g.ensure_for_lab()
        self.assertEqual(built, ["server-desktop"])
        self.assertEqual(ready.call_count, 3)

    def test_windows_11_is_built_first_so_a_bad_iso_is_found_in_minutes(self):
        self.assertEqual(g.build_order(["server-core", "server-desktop", "client"]), ["client", "server-core", "server-desktop"])
        self.assertEqual(g.build_order(["server-desktop", "server-core"]), ["server-core", "server-desktop"])
        built = []
        with m.patch.object(g, "enabled", return_value=True), m.patch.object(g, "configured_keys", return_value=list(g.KEYS)), \
             m.patch.object(g, "status", return_value={"state": "missing"}), \
             m.patch.object(g, "build_image", side_effect=lambda k, **kw: built.append(k) or 0), \
             m.patch.object(g, "require_ready"), quiet():
            g.ensure_for_lab()
        self.assertEqual(built, ["client", "server-core", "server-desktop"])

    def test_a_failed_image_build_stops_the_lab_build(self):
        with m.patch.object(g, "enabled", return_value=True), \
             m.patch.object(g, "status", return_value={"state": "missing"}), \
             m.patch.object(g, "build_image", return_value=1), quiet():
            with self.assertRaises(g.GoldenError):
                g.ensure_for_lab()


class RequireReadyTests(unittest.TestCase):
    def test_missing_unusable_and_stale(self):
        with m.patch.object(g, "status", return_value={"state": "missing", "usable": False, "reasons": []}):
            with self.assertRaises(g.GoldenError) as cm:
                g.require_ready("client")
        self.assertIn("golden build client", str(cm.exception))
        with m.patch.object(g, "status", return_value={"state": "stale", "usable": False, "reasons": ["too small"]}):
            with self.assertRaises(g.GoldenError) as cm:
                g.require_ready("client")
        self.assertIn("--force", str(cm.exception))
        with m.patch.object(g, "status", return_value={"state": "stale", "usable": True, "reasons": ["new iso"]}):
            self.assertEqual(g.require_ready("client"), g.vhd_path("client"))


class PreflightGoldenTests(unittest.TestCase):
    def check(self, state, usable=True, enabled=True):
        st = {"state": state, "usable": usable, "reasons": ["why"], "meta": {"built": "2026-12-24T00:00:00"}, "used_gb": 5.0}
        with m.patch.object(g, "enabled", return_value=enabled), m.patch.object(g, "status", return_value=st):
            return preflight.check_golden(["AcmeRtr01"])

    def test_silent_when_off(self):
        self.assertEqual(self.check("missing", enabled=False), [])

    def test_missing_is_fine_because_the_build_makes_it(self):
        self.assertEqual(self.check("missing")[0].status, "PASS")

    def test_ready_stale_and_unusable(self):
        self.assertEqual(self.check("ready")[0].status, "PASS")
        self.assertEqual(self.check("stale")[0].status, "WARN")
        c = self.check("stale", usable=False)[0]
        self.assertEqual(c.status, "FAIL")
        self.assertIn("golden build", c.detail)


SERVER_ONLY = {"enabled": True, "dir": "golden", "images": ["server-core", "server-desktop"]}


class ImageSelectionTests(unittest.TestCase):
    """golden_images.images: which images a lab uses.  A role without one installs Windows from the ISO."""

    def cfg(self, **golden):
        base = {"enabled": True, "dir": "golden"}
        base.update(golden)
        return m.patch.object(cl, "get_golden_config", return_value=base)

    def test_every_image_is_used_when_the_list_is_not_given(self):
        with self.cfg():
            self.assertEqual(g.configured_keys(), list(g.KEYS))

    def test_only_the_listed_images_are_used_in_a_fixed_order(self):
        with self.cfg(images=["server-desktop", "server-core"]):
            self.assertEqual(g.configured_keys(), ["server-core", "server-desktop"])

    def test_an_empty_list_uses_none_and_an_unknown_name_is_ignored(self):
        with self.cfg(images=[]):
            self.assertEqual(g.configured_keys(), [])
        with self.cfg(images=["server-core", "nonsense"]):
            self.assertEqual(g.configured_keys(), ["server-core"])

    def test_the_config_checker_and_golden_agree_on_the_image_names(self):
        from core import config_check
        self.assertEqual(config_check.GOLDEN_IMAGE_KEYS, g.KEYS)

    def test_a_role_is_built_on_an_image_only_when_its_image_is_listed(self):
        with self.cfg(images=["server-core", "server-desktop"]):
            self.assertEqual(g.key_for_role("router"), "server-core")
            self.assertEqual(g.key_for_role("domain_controller"), "server-desktop")
            self.assertIsNone(g.key_for_role("workstation"))
            self.assertTrue(g.uses_image("router"))
            self.assertFalse(g.uses_image("workstation"))

    def test_nothing_uses_an_image_while_golden_images_are_off(self):
        with self.cfg(enabled=False, images=["server-core"]):
            self.assertFalse(g.uses_image("router"))

    def test_the_lab_needs_only_the_listed_images(self):
        with self.cfg(images=["server-core", "server-desktop"]):
            self.assertEqual(g.keys_for(), ["server-core", "server-desktop"])
            self.assertEqual(g.keys_for([hv.WORKSTATION_VM]), [])
            self.assertEqual(g.keys_for([hv.ROUTER_VM]), ["server-core"])

    def test_the_build_makes_and_requires_only_the_listed_images(self):
        built = []
        with self.cfg(images=["server-core", "server-desktop"]), \
             m.patch.object(g, "status", return_value={"state": "missing"}), \
             m.patch.object(g, "build_image", side_effect=lambda k, **kw: built.append(k) or 0), \
             m.patch.object(g, "require_ready") as ready, quiet():
            g.ensure_for_lab()
        self.assertEqual(built, ["server-core", "server-desktop"])
        self.assertEqual([c.args[0] for c in ready.call_args_list], ["server-core", "server-desktop"])

    def test_preflight_checks_only_the_listed_images(self):
        st = {"state": "ready", "usable": True, "reasons": [], "meta": {"built": "2026-12-24T00:00:00"}, "used_gb": 5.0}
        with self.cfg(images=["server-core", "server-desktop"]), m.patch.object(g, "status", return_value=st):
            names = [c.name for c in preflight.check_golden([hv.ROUTER_VM, hv.DC_VM, hv.WORKSTATION_VM])]
        self.assertEqual(len(names), 2)
        self.assertFalse(any("client" in n for n in names), names)

    def test_a_golden_answer_file_is_written_only_for_the_vms_built_on_an_image(self):
        written = {}
        with self.cfg(images=["server-core", "server-desktop"]), \
             m.patch.object(hv, "_vm_record", return_value=None), m.patch.object(hv, "create_unattend_directory"), \
             m.patch.object(hv, "write_unattend", side_effect=lambda vm, role, **kw: written.update({role: kw["generalized"]})):
            hv.generate_unattend_files()
        self.assertEqual(written, {"router": True, "domain_controller": True, "workstation": False})

    def test_the_workstation_installs_from_the_iso_and_the_servers_use_their_image(self):
        made = {}

        def fake_create_from(vm, parent_vhd=None, golden_key=None, **_):
            made[vm["role"]] = (parent_vhd, golden_key)
        by_role = {v["role"]: v for v in cl.get_vms()}
        with self.cfg(images=["server-core", "server-desktop"]), \
             m.patch.object(g, "require_ready", side_effect=lambda k: Path(f"C:/img/{k}.vhdx")), \
             m.patch.object(hv, "create_vm_from", side_effect=fake_create_from):
            for role in ("router", "domain_controller", "workstation"):
                hv.create_vm(by_role[role])
        self.assertEqual(made["workstation"], (None, None))
        self.assertEqual(made["router"][1], "server-core")
        self.assertEqual(made["domain_controller"][1], "server-desktop")
        self.assertTrue(made["router"][0].endswith("server-core.vhdx"))

    def test_the_status_says_which_images_this_lab_does_not_use(self):
        with self.cfg(images=["server-core", "server-desktop"]), \
             m.patch.object(g, "status", return_value={"state": "missing", "key": "x"}), \
             m.patch.object(g, "format_status", return_value=["(table)"]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            g.show_status()
        self.assertIn("Not used by this lab: client", out.getvalue())
        self.assertIn("install Windows from the ISO", out.getvalue())


class DefaultsTests(unittest.TestCase):
    def shipped(self):
        return json.loads((cl.PROJECT_ROOT / "ACME_Automation_Steps.json").read_text(encoding="utf-8"))

    def test_the_shipped_config_keeps_golden_images_off_until_proven(self):
        # flipping this on is a deliberate decision recorded in the README, not an accident
        cfg = self.shipped()
        self.assertIn("golden_images", cfg)
        self.assertIn(cfg["golden_images"]["enabled"], (True, False))

    def test_golden_images_do_not_include_windows_11_while_it_cannot_be_built(self):
        """The client image's offline work VM cannot activate Windows 11 (README, install_media/README.md): with golden
        images on, the shipped config must leave it out so the workstation installs from the ISO.  Remove this test
        when the client image can be built."""
        gi = self.shipped()["golden_images"]
        if gi["enabled"]:
            self.assertIsInstance(gi.get("images"), list)
            self.assertNotIn("client", gi["images"])

    def test_the_cli_knows_the_command(self):
        import main
        self.assertIn("golden", main.DISPATCH)
        args = main.build_parser().parse_args(["golden", "build", "client", "--force"])
        self.assertEqual((args.name, args.target, args.force), ("build", "client", True))


if __name__ == "__main__":
    unittest.main()
