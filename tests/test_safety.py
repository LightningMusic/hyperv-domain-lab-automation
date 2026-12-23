"""
Offline tests of the safety logic (no Hyper-V, no PowerShell, no VMs).

Run from the project root:   python -m unittest discover -s tests -t . -v
"""
import re
import unittest
import xml.dom.minidom

import config_loader as cl
from core import ownership
from core import preflight, teardown
from utils.powershell_runner import redact


class ContainmentTests(unittest.TestCase):
    def test_relative_path_resolves_inside_project(self):
        self.assertTrue(cl._abs("LabVMs").startswith(str(cl.PROJECT_ROOT)))

    def test_absolute_path_elsewhere_is_rejected(self):
        with self.assertRaises(cl.ConfigError):
            cl._abs(r"C:\Windows\Temp\evil")

    def test_dotdot_escape_is_rejected(self):
        with self.assertRaises(cl.ConfigError):
            cl._abs(r"..\..\somewhere")

    def test_absolute_path_inside_project_is_allowed(self):
        inside = str(cl.PROJECT_ROOT / "LabVMs")
        self.assertEqual(cl._abs(inside), inside)

    def test_shipped_config_paths_are_all_inside_project(self):
        for p in (cl.get_lab_root(), cl.get_unattend_dir(), cl.get_log_dir(),
                  cl.get_server_iso(), cl.get_win11_iso()):
            self.assertTrue(cl.is_within_project(p), p)

    def test_assert_inside_project(self):
        ownership.assert_inside_project(cl.PROJECT_ROOT / "LabVMs" / "x.vhdx")
        with self.assertRaises(ownership.OwnershipError):
            ownership.assert_inside_project(r"D:\Anything\else.vhdx")


class OwnershipTests(unittest.TestCase):
    def test_tag_must_be_exact_token(self):
        t = ownership.tag()
        self.assertTrue(ownership.is_ours(f"{t} kind=vm"))
        self.assertTrue(ownership.is_ours(t))
        self.assertFalse(ownership.is_ours(f"{t}2 kind=vm"))     # different lab id
        self.assertFalse(ownership.is_ours(f"prefix {t}"))       # tag not at start
        self.assertFalse(ownership.is_ours(""))
        self.assertFalse(ownership.is_ours(None))
        self.assertFalse(ownership.is_ours("some other tool's note"))

    def test_note_round_trips(self):
        self.assertTrue(ownership.is_ours(ownership.note("vm")))

    def test_only_configured_names_are_allowed(self):
        for name in ownership.lab_vm_names():
            ownership.assert_vm_allowed(name)
        for foreign in ("CcdcLab-DC", "SomeoneElsesVM", ""):
            with self.assertRaises(ownership.OwnershipError):
                ownership.assert_vm_allowed(foreign)
        with self.assertRaises(ownership.OwnershipError):
            ownership.assert_switch_allowed("Default Switch")


class RedactionTests(unittest.TestCase):
    def test_passwords_are_masked(self):
        for text in ('ConvertTo-SecureString "Hunter2!" -AsPlainText -Force',
                     "ConvertTo-SecureString 'Hunter2!' -AsPlainText -Force",
                     "<Value>Hunter2!</Value>"):
            self.assertNotIn("Hunter2!", redact(text), text)

    def test_none_and_empty_pass_through(self):
        self.assertIsNone(redact(None))
        self.assertEqual(redact(""), "")


class ChildEnvTests(unittest.TestCase):
    def test_pwsh7_module_path_is_not_inherited(self):
        import os
        import unittest.mock as m
        from utils.powershell_runner import child_env
        with m.patch.dict(os.environ, {"PSModulePath": r"C:\Program Files\PowerShell\7\Modules", "KEEP": "1"}):
            env = child_env()
        self.assertNotIn("PSMODULEPATH", {k.upper() for k in env})
        self.assertEqual(env.get("KEEP"), "1")          # everything else is passed through


class CredentialFallbackTests(unittest.TestCase):
    def setUp(self):
        import unittest.mock as m
        import core.hyperv_manager as hv
        self.hv = hv
        hv._DOMAIN_ACCOUNT_VMS.discard("AcmePDC01")
        pw = m.patch.object(hv, "get_admin_password", return_value="Unit-Test-Pw-12")
        pw.start()
        self.addCleanup(pw.stop)

    def tearDown(self):
        self.hv._DOMAIN_ACCOUNT_VMS.discard("AcmePDC01")

    def test_falls_back_to_domain_account_and_remembers_it(self):
        import unittest.mock as m
        calls = []

        def fake_run_ps(script, **kw):
            calls.append(script)
            if "PSCredential ('Administrator'" in script:
                raise RuntimeError("ERR: The credential is invalid.")
            return "ok"

        with m.patch.object(self.hv, "run_ps", fake_run_ps):
            self.assertEqual(self.hv.exec_in_vm("AcmePDC01", "x", return_output=True), "ok")
            self.assertEqual(len(calls), 2)                  # local rejected, then ACME\Administrator
            self.assertIn("ACME\\Administrator", calls[1])
            self.hv.exec_in_vm("AcmePDC01", "x")
            self.assertEqual(len(calls), 3)                  # remembered: straight to the domain form

    def test_other_errors_are_not_retried_with_the_other_account(self):
        import unittest.mock as m
        calls = []

        def fake_run_ps(script, **kw):
            calls.append(script)
            raise RuntimeError("something else went wrong")

        with m.patch.object(self.hv, "run_ps", fake_run_ps):
            with self.assertRaises(RuntimeError):
                self.hv.exec_in_vm("AcmePDC01", "x")
        self.assertEqual(len(calls), 1)

    def test_foreign_vm_is_refused_before_any_powershell_runs(self):
        import unittest.mock as m
        with m.patch.object(self.hv, "run_ps") as rp:
            with self.assertRaises(ownership.OwnershipError):
                self.hv.exec_in_vm("CcdcLab-DC", "x")
            rp.assert_not_called()

    def test_no_module_carries_its_own_hardcoded_credential_wrapper(self):
        import pathlib
        root = pathlib.Path(cl.PROJECT_ROOT)
        offenders = []
        for sub in ("core", "domain", "infrastructure"):
            for f in (root / sub).glob("*.py"):
                if f.name == "hyperv_manager.py":
                    continue
                if re.search(r"""PSCredential\s*\(\s*["']Administrator["']\s*,""", f.read_text(encoding="utf-8")):
                    offenders.append(f"{sub}/{f.name}")
        self.assertEqual(offenders, [], "use core.hyperv_manager.exec_in_vm instead")


class BootKeyGuardTests(unittest.TestCase):
    def _start(self, media_count):
        import unittest.mock as m
        import core.hyperv_manager as hv
        with m.patch.object(hv, "_vm_record", return_value={"Name": "AcmeWks1001", "State": "Off", "Owned": True}), \
             m.patch.object(hv, "run_ps", return_value=str(media_count)), \
             m.patch.object(hv, "_send_boot_keypress") as key:
            hv.start_vm("AcmeWks1001", first_boot=True)
        return key

    def test_key_is_sent_only_while_install_media_is_mounted(self):
        self._start(2).assert_called_once()

    def test_installed_vm_with_ejected_media_never_gets_the_boot_key(self):
        self._start(0).assert_not_called()

    def test_finalize_install_refuses_a_vm_that_is_not_ours(self):
        import unittest.mock as m
        import core.hyperv_manager as hv
        with m.patch.object(hv, "_vm_record", return_value={"Name": "AcmeWks1001", "State": "Off", "Owned": False}), \
             m.patch.object(hv, "run_ps") as rp:
            with self.assertRaises(ownership.OwnershipError):
                hv.finalize_install("AcmeWks1001")
            rp.assert_not_called()


class LicenseCheckTests(unittest.TestCase):
    def test_parse_license(self):
        from core.hyperv_manager import parse_license
        good = parse_license("1|259200|Windows(R), ServerStandardEval edition")
        self.assertTrue(good["ok"]); self.assertEqual(good["grace_minutes"], 259200)
        bad = parse_license("5|0|Windows(R), EnterpriseEval edition")          # the expired Win11 eval we hit
        self.assertFalse(bad["ok"]); self.assertEqual(bad["status"], 5)
        self.assertFalse(parse_license("")["ok"])
        self.assertFalse(parse_license("garbage")["ok"])

    def test_expired_vm_is_reported_with_the_fix(self):
        import unittest.mock as m
        import core.hyperv_manager as hv
        states = {"AcmeRtr01": "1|259200|x", "AcmeWks1001": "5|0|Windows(R), EnterpriseEval edition"}
        with m.patch.object(hv, "exec_in_vm", side_effect=lambda vm, *a, **k: states[vm]):
            problems = hv.license_problems(["AcmeRtr01", "AcmeWks1001"])
        self.assertEqual(len(problems), 1)
        self.assertIn("AcmeWks1001", problems[0]); self.assertIn("evaluation ISO", problems[0])


class DistinguishedNameTests(unittest.TestCase):
    def test_ou_path_is_written_leaf_first(self):
        from domain.dn import domain_dn, ou_dn
        base = domain_dn("ad.acme.edu")
        self.assertEqual(base, "DC=ad,DC=acme,DC=edu")
        self.assertEqual(ou_dn("CorporateOffice", base), "OU=CorporateOffice," + base)
        self.assertEqual(ou_dn("CorporateOffice/Users/SecTest", base),
                         "OU=SecTest,OU=Users,OU=CorporateOffice," + base)
        self.assertEqual(ou_dn("", base), base)

    def test_every_configured_ou_parent_exists_before_its_child(self):
        # OUs are created shallowest-first, so each parent must already be in the list
        ous = set(cl.get_ous())
        for ou in ous:
            parent = "/".join(ou.split("/")[:-1])
            self.assertTrue(parent == "" or parent in ous, f"{ou}: parent {parent} is not itself configured")


class DhcpPlanTests(unittest.TestCase):
    def test_scope_id_and_exclusion_clipping(self):
        from domain import dhcp_config as d
        cfg = cl.get_dhcp_config()
        self.assertEqual(d.scope_id_for(cfg), "192.168.4.0")
        s, e = cfg["start_ip"], cfg["end_ip"]
        for ex in cfg.get("exclusions", []):                   # the shipped ones are outside the scope
            self.assertIsNone(d.clip_exclusion(ex, s, e), ex)
        self.assertEqual(d.clip_exclusion("192.168.4.90-192.168.4.120", "192.168.4.100", "192.168.4.249"),
                         ("192.168.4.100", "192.168.4.120"))   # partial overlap is clipped
        self.assertEqual(d.clip_exclusion("192.168.4.150-192.168.4.160", "192.168.4.100", "192.168.4.249"),
                         ("192.168.4.150", "192.168.4.160"))   # inside is kept


class RouterScriptTests(unittest.TestCase):
    def test_no_unfilled_placeholders_and_reboot_stage_is_separate(self):
        import re
        from core import network_config as nc
        prep = nc._fill(nc._ROUTER_PREP, gateway="192.168.4.1", prefix="24")
        self.assertIsNone(re.search(r"__[A-Z]+__", prep))
        self.assertIsNone(re.search(r"__[A-Z]+__", nc._ROUTER_NAT))
        self.assertIn("NEEDS_REBOOT", prep)                       # stage 1 reports the need
        self.assertNotIn("Install-RemoteAccess", prep)            # ...and never uses the role itself
        self.assertIn("Install-RemoteAccess", nc._ROUTER_NAT)     # stage 2 (post-reboot) does


class UnattendTests(unittest.TestCase):
    def setUp(self):
        import unittest.mock as m
        import core.hyperv_manager as hv
        self.hv = hv
        # the password normally comes from .secrets/ (created only by `build`); never read it in a unit test
        self._pw = m.patch.object(hv, "get_admin_password", return_value="Unit-Test-Pw-12")
        self._pw.start()
        self.addCleanup(self._pw.stop)

    def test_xml_is_well_formed_and_sets_name_and_edition(self):
        doc = xml.dom.minidom.parseString(self.hv._unattend_xml("AcmePDC01", 2))
        self.assertIn("AcmePDC01", [n.firstChild.data for n in doc.getElementsByTagName("ComputerName")])
        self.assertIn("2", [n.firstChild.data for n in doc.getElementsByTagName("Value")])

    def test_special_characters_in_password_are_escaped(self):
        import unittest.mock as m
        with m.patch.object(self.hv, "get_admin_password", return_value="a&b<c>\"'"):
            xml.dom.minidom.parseString(self.hv._unattend_xml("AcmePDC01", 2))   # must not raise

    def test_every_role_has_an_install_profile(self):
        for vm in cl.get_vms():
            iso, flavor, idx = self.hv._install_profile(vm["role"])
            self.assertTrue(iso.endswith(".iso"))
            self.assertIn(flavor, ("server", "client"))
            self.assertGreaterEqual(idx, 1)


def _facts(**over):
    base = {"vmms": "Running", "freeMemGB": 40.0, "vms": [], "registered": [],
            "switches": [{"Name": "Default Switch", "Id": cl.get_uplink_switch_id(), "Type": "Internal", "Owned": False}],
            "ips": ["10.0.0.5/24"], "nats": []}
    base.update(over)
    return base


class PreflightTests(unittest.TestCase):
    def test_free_name_passes(self):
        res = preflight.check_vm_collisions(_facts(), ["AcmePDC01"])
        self.assertEqual(res[0].status, "PASS")

    def test_vm_with_our_tag_is_reused(self):
        facts = _facts(vms=[{"Name": "AcmePDC01", "State": "Off", "Owned": True}])
        self.assertEqual(preflight.check_vm_collisions(facts, ["AcmePDC01"])[0].status, "PASS")

    def test_vm_without_our_tag_fails(self):
        facts = _facts(vms=[{"Name": "AcmePDC01", "State": "Off", "Owned": False}])
        self.assertEqual(preflight.check_vm_collisions(facts, ["AcmePDC01"])[0].status, "FAIL")

    def test_ghost_record_fails_with_doctor_hint(self):
        facts = _facts(registered=[{"Name": "AcmePDC01", "Health": 25}])
        res = preflight.check_vm_collisions(facts, ["AcmePDC01"])[0]
        self.assertEqual(res.status, "FAIL")
        self.assertIn("doctor", res.detail)

    def test_foreign_switch_with_our_name_fails(self):
        sw = {"Name": cl.get_internal_switch(), "Id": "x", "Type": "Private", "Owned": False}
        facts = _facts(switches=_facts()["switches"] + [sw])
        self.assertEqual(preflight.check_switches(facts)[0].status, "FAIL")

    def test_non_private_own_switch_fails(self):
        sw = {"Name": cl.get_internal_switch(), "Id": "x", "Type": "Internal", "Owned": True}
        facts = _facts(switches=_facts()["switches"] + [sw])
        self.assertEqual(preflight.check_switches(facts)[0].status, "FAIL")

    def test_missing_uplink_switch_fails(self):
        self.assertEqual(preflight.check_switches(_facts(switches=[]))[-1].status, "FAIL")

    def test_subnet_overlap_with_host_ip_or_nat_fails(self):
        self.assertEqual(preflight.check_subnet_overlap(_facts(ips=["192.168.4.254/24"])).status, "FAIL")
        self.assertEqual(preflight.check_subnet_overlap(_facts(nats=["192.168.0.0/16"])).status, "FAIL")
        self.assertEqual(preflight.check_subnet_overlap(_facts()).status, "PASS")

    def test_not_enough_ram_fails(self):
        res = preflight.check_ram(_facts(freeMemGB=6.0), ["AcmeRtr01", "AcmePDC01", "AcmeWks1001"], 8)
        self.assertEqual(res.status, "FAIL")

    def test_running_vms_are_not_counted_twice_when_resuming(self):
        names = ["AcmeRtr01", "AcmePDC01", "AcmeWks1001"]
        running = [{"Name": n, "State": "Running", "Owned": True} for n in names]
        # 13 GB free after the lab already started: passes only because running VMs aren't re-counted
        self.assertEqual(preflight.check_ram(_facts(freeMemGB=13.0, vms=running), names, 8).status, "PASS")
        self.assertEqual(preflight.check_ram(_facts(freeMemGB=13.0), names, 8).status, "FAIL")

    def test_shipped_vm_specs_meet_os_minimums(self):
        self.assertTrue(all(c.status == "PASS" for c in preflight.check_vm_specs()))

    def test_stopped_hyperv_fails(self):
        self.assertEqual(preflight.check_hyperv(_facts(vmms="Stopped")).status, "FAIL")


class TeardownPlanTests(unittest.TestCase):
    def test_only_tagged_objects_are_planned_and_others_are_skipped(self):
        facts = _facts(
            vms=[{"Name": "AcmeRtr01", "State": "Off", "Owned": True},     # ours
                 {"Name": "AcmePDC01", "State": "Off", "Owned": False},                       # same name, NOT ours
                 {"Name": "CcdcLab-DC", "State": "Off", "Owned": False}],                     # unrelated lab
            switches=[{"Name": cl.get_internal_switch(), "Id": "a", "Type": "Private", "Owned": True}],
        )
        plan = teardown.build_plan(facts)
        self.assertEqual(plan["vms"], ["AcmeRtr01"])
        self.assertEqual(plan["switches"], [cl.get_internal_switch()])
        self.assertTrue(any("AcmePDC01" in s for s in plan["skipped"]))
        self.assertFalse(any("Ccdc" in s for s in plan["skipped"] + plan["vms"]))

    def test_foreign_switch_is_never_planned(self):
        facts = _facts(switches=[{"Name": cl.get_internal_switch(), "Id": "a", "Type": "Internal", "Owned": False}])
        plan = teardown.build_plan(facts)
        self.assertEqual(plan["switches"], [])
        self.assertEqual(len(plan["skipped"]), 1)

    def test_ghosts_are_reported_not_removed_by_teardown(self):
        plan = teardown.build_plan(_facts(registered=[{"Name": "AcmePDC01", "Health": 25}]))
        self.assertEqual(plan["ghosts"], ["AcmePDC01"])
        self.assertEqual(plan["vms"], [])

    def test_dry_run_changes_nothing(self):
        import unittest.mock as m
        with m.patch.object(teardown, "build_plan", return_value={"vms": ["AcmeRtr01"], "switches": [],
                                                                  "skipped": [], "ghosts": []}), \
             m.patch.object(teardown, "_remove_vm") as rv, m.patch.object(teardown, "_remove_switch") as rs, \
             m.patch.object(teardown, "_clean_generated") as cg:
            teardown.teardown(dry_run=True)
            rv.assert_not_called(); rs.assert_not_called(); cg.assert_not_called()

    def test_wrong_confirmation_cancels(self):
        import unittest.mock as m
        with m.patch.object(teardown, "build_plan", return_value={"vms": ["AcmeRtr01"], "switches": [],
                                                                  "skipped": [], "ghosts": []}), \
             m.patch.object(teardown, "_remove_vm") as rv:
            teardown.teardown(input_fn=lambda _: "yes please")
            rv.assert_not_called()


if __name__ == "__main__":
    unittest.main()
