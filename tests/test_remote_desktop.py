"""
Offline tests of Remote Desktop (infrastructure/remote_desktop.py, its verify checks, config check and
build phase).  The config's "remote_desktop" section used to be read by nothing; these pin down that it now
turns RDP on, where, and how `verify` checks it.  No VMs: the scripts are rendered and inspected and the
guest layer is faked.
"""
import contextlib
import copy
import io
import re
import unittest
import unittest.mock as m

import config_loader as cl
from core import config_check, verify as v
from infrastructure import remote_desktop as rdp
from tests import test_verify as tv
from utils import ps_scripts

SHIPPED = copy.deepcopy(cl.load_config())
DC = cl.get_dc_name()
WS = cl.get_workstation_name()
ROUTER = cl.get_router_name()


def cfg_with(**section):
    cfg = copy.deepcopy(SHIPPED)
    cfg["remote_desktop"] = {"enable": True, **section}
    return cfg


class ConfigCase(unittest.TestCase):
    def setUp(self):
        p = m.patch.object(cl, "load_config", return_value=cfg_with())
        p.start()
        self.addCleanup(p.stop)


def quiet(fn, *a, **k):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*a, **k)
    return result, out.getvalue()


class Guest:
    """A guest whose RDP listener comes up (or not), recording what it was asked."""

    def __init__(self, listening=True):
        self.calls, self.listening = [], listening

    def __call__(self, vm, script):
        self.calls.append((vm, script))
        return f"rdp_listening={self.listening}"


# ── what is switched on, and where ───────────────────────────────────────────

class TargetTests(ConfigCase):
    def test_the_shipped_config_turns_it_on_for_the_dc_and_the_workstation(self):
        self.assertIs(SHIPPED["remote_desktop"]["enable"], True)
        self.assertEqual(rdp.targets(), [DC, WS])

    def test_the_router_is_never_a_target(self):
        self.assertNotIn(ROUTER, rdp.targets())
        cl.load_config()["remote_desktop"]["roles"] = ["router", "workstation"]
        self.assertEqual(rdp.targets(), [WS], "even if the config asks for it, the router is skipped by the code")

    def test_roles_choose_the_machines(self):
        cl.load_config()["remote_desktop"]["roles"] = ["workstation"]
        self.assertEqual(rdp.targets(), [WS])
        cl.load_config()["remote_desktop"]["roles"] = []
        self.assertEqual(rdp.targets(), [])

    def test_the_order_is_dc_then_workstation_whatever_the_config_says(self):
        cl.load_config()["remote_desktop"]["roles"] = ["workstation", "domain_controller"]
        self.assertEqual(rdp.targets(), [DC, WS])

    def test_off_unless_the_config_says_so(self):
        cfg = copy.deepcopy(SHIPPED)
        del cfg["remote_desktop"]
        with m.patch.object(cl, "load_config", return_value=cfg):
            self.assertFalse(rdp.enabled())
            self.assertEqual(cl.get_remote_desktop_config()["roles"], ["domain_controller", "workstation"])

    def test_a_note_in_the_section_is_not_a_setting(self):
        self.assertNotIn("_note", cl.get_remote_desktop_config())


# ── the scripts ──────────────────────────────────────────────────────────────

class ScriptTests(unittest.TestCase):
    def script(self):
        return ps_scripts.render("guest/rdp_enable")

    def test_it_allows_connections_and_requires_nla(self):
        text = self.script()
        self.assertRegex(text, r"fDenyTSConnections -Value 0")
        self.assertRegex(text, r"RDP-Tcp\" -Name UserAuthentication -Value 1")

    def test_it_opens_only_the_built_in_remote_desktop_rule_group_by_resource_id(self):
        text = self.script()
        self.assertIn("Enable-NetFirewallRule -Group '@FirewallAPI.dll,-28752'", text)
        self.assertEqual(text.count("Enable-NetFirewallRule"), 1)
        self.assertNotRegex(text, r"New-NetFirewallRule|Disable-NetFirewallRule|Set-NetFirewallProfile")

    def test_it_makes_sure_the_service_runs_and_reports_the_listener(self):
        text = self.script()
        self.assertIn("Set-Service -Name TermService -StartupType Automatic", text)
        self.assertIn("Start-Service -Name TermService", text)
        self.assertIn("-LocalPort 3389 -State Listen", text)
        self.assertIn('"rdp_listening=$listening"', text)

    def test_it_changes_nothing_else(self):
        text = self.script()
        self.assertNotRegex(text, r"Remove-|Restart-|Stop-|Add-LocalGroupMember|Set-NetFirewallProfile|ConvertTo-SecureString")

    def test_the_probe_reads_only(self):
        body = "\n".join(ln for ln in ps_scripts.path_of("probes/rdp").read_text(encoding="utf-8").splitlines()
                         if not ln.lstrip().startswith("#"))
        self.assertIsNone(re.search(r"\b(Set|New|Add|Remove|Restart|Stop|Start|Enable|Disable)-[A-Za-z]+", body))
        for key in ("rdp_allowed", "rdp_nla", "rdp_firewall", "rdp_service", "rdp_listening"):
            self.assertIn(key + "=", body)

    def test_the_listener_report_is_parsed_strictly(self):
        self.assertTrue(rdp.is_listening("noise\nrdp_listening=True\n"))
        self.assertFalse(rdp.is_listening("rdp_listening=False"))
        self.assertFalse(rdp.is_listening(""))
        self.assertFalse(rdp.is_listening(None))
        self.assertFalse(rdp.is_listening("rdp_listening_not=True"))


# ── applying it ──────────────────────────────────────────────────────────────

class ConfigureTests(ConfigCase):
    def test_each_target_is_switched_on_in_order(self):
        guest = Guest()
        quiet(rdp.configure_remote_desktop, run=guest)
        self.assertEqual([vm for vm, _ in guest.calls], [DC, WS])
        for _vm, script in guest.calls:
            self.assertIn("fDenyTSConnections", script)

    def test_the_router_gets_nothing(self):
        guest = Guest()
        quiet(rdp.configure_remote_desktop, run=guest)
        self.assertNotIn(ROUTER, [vm for vm, _ in guest.calls])

    def test_disabled_does_nothing(self):
        cl.load_config()["remote_desktop"]["enable"] = False
        guest = Guest()
        _, text = quiet(rdp.configure_remote_desktop, run=guest)
        self.assertEqual(guest.calls, [])
        self.assertIn("Disabled", text)

    def test_nothing_listening_afterwards_stops_the_build_and_names_the_vm(self):
        with self.assertRaises(RuntimeError) as ctx:
            quiet(rdp.configure_remote_desktop, run=Guest(listening=False))
        self.assertIn(DC, str(ctx.exception))
        self.assertIn("3389", str(ctx.exception))

    def test_it_is_safe_to_run_again(self):
        a, b = Guest(), Guest()
        quiet(rdp.configure_remote_desktop, run=a)
        quiet(rdp.configure_remote_desktop, run=b)
        self.assertEqual(a.calls, b.calls)


class BuildTests(unittest.TestCase):
    def test_remote_desktop_is_a_phase_after_the_domain_join_and_before_group_policy(self):
        import core.environment_builder as eb
        seen = []
        with m.patch.object(eb, "_run_phase", side_effect=lambda title, func: seen.append(title)), \
                contextlib.redirect_stdout(io.StringIO()):
            eb.build_lab()
        self.assertEqual(seen[seen.index("Domain Join"):seen.index("Group Policy") + 1], ["Domain Join", "Remote Desktop", "Group Policy"])

    def test_the_phase_turns_it_on(self):
        import core.environment_builder as eb
        with m.patch.object(eb, "configure_remote_desktop") as run:
            eb.enable_remote_desktop()
        run.assert_called_once_with()


# ── verify ───────────────────────────────────────────────────────────────────

class VerifyTests(unittest.TestCase):
    EXP = tv.EXP

    def test_the_expectations_come_from_the_config(self):
        self.assertEqual(self.EXP.rdp, {"enabled": True, "vms": [DC, WS]})
        self.assertIn("rdp", v.build_probes(self.EXP))

    def test_a_correct_lab_passes_on_both_machines(self):
        for evaluate in (v.eval_dc_rdp, v.eval_ws_rdp):
            results = evaluate(tv.good_rdp(), self.EXP)
            self.assertEqual(len(results), 2)
            self.assertEqual([r for r in results if r.status != "PASS"], [])
        self.assertIn(DC, v.eval_dc_rdp(tv.good_rdp(), self.EXP)[0].name)
        self.assertIn(WS, v.eval_ws_rdp(tv.good_rdp(), self.EXP)[0].name)

    def fails(self, mutate):
        text = mutate(tv.good_rdp())
        self.assertNotEqual(text, tv.good_rdp())
        return " | ".join(f"{r.name}: {r.detail}" for r in v.eval_dc_rdp(text, self.EXP) if r.status == "FAIL")

    def test_rdp_still_denied_fails(self):
        self.assertIn("allowed=False", self.fails(lambda t: t.replace("rdp_allowed=True", "rdp_allowed=False")))

    def test_nla_not_required_fails(self):
        self.assertIn("nla=False", self.fails(lambda t: t.replace("rdp_nla=True", "rdp_nla=False")))

    def test_a_closed_firewall_a_stopped_service_or_no_listener_fail_and_say_which(self):
        self.assertIn("firewall rule enabled", self.fails(lambda t: t.replace("rdp_firewall=True", "rdp_firewall=False")))
        self.assertIn("service running", self.fails(lambda t: t.replace("rdp_service=Running", "rdp_service=Stopped")))
        self.assertIn("listening on 3389", self.fails(lambda t: t.replace("rdp_listening=True", "rdp_listening=False")))

    def test_empty_output_fails_rather_than_passes(self):
        self.assertEqual(len([r for r in v.eval_dc_rdp("", self.EXP) if r.status == "FAIL"]), 2)

    def test_when_it_is_off_nothing_is_probed(self):
        cfg = cfg_with(enable=False)
        with m.patch.object(cl, "load_config", return_value=cfg):
            exp = v.Expectations.from_config()
        self.assertEqual(exp.rdp, {"enabled": False, "vms": []})
        self.assertNotIn("rdp", v.build_probes(exp))

    def test_only_the_chosen_machines_are_probed(self):
        with m.patch.object(cl, "load_config", return_value=cfg_with(roles=["workstation"])):
            exp = v.Expectations.from_config()
        self.assertEqual(exp.rdp["vms"], [WS])

    def test_the_healthy_lab_run_includes_the_rdp_checks(self):
        runner = tv.RunnerTests("test_healthy_lab_has_no_failures")
        runner.setUp()
        results, _ = runner.run_with(runner.running())
        rdp_results = [r for r in results if r.group == "remote desktop"]
        self.assertEqual(len(rdp_results), 4)
        self.assertEqual([r for r in results if r.status != "PASS"], [])


# ── the config check ─────────────────────────────────────────────────────────

class ConfigCheckTests(unittest.TestCase):
    def issues(self, section, level=None):
        cfg = copy.deepcopy(SHIPPED)
        cfg["remote_desktop"] = section
        return [i for i in config_check.validate(cfg) if level in (None, i.level)]

    def test_the_shipped_section_is_clean(self):
        self.assertEqual(config_check.validate(SHIPPED), [])

    def test_the_router_is_refused_with_the_reason(self):
        errors = self.issues({"enable": True, "roles": ["router"]}, "ERROR")
        self.assertEqual(len(errors), 1)
        self.assertIn("only door", errors[0].message)

    def test_wrong_shapes_and_unknown_roles_are_errors(self):
        self.assertTrue(self.issues({"enable": "yes"}, "ERROR"))
        self.assertTrue(self.issues({"enable": True, "roles": "workstation"}, "ERROR"))
        self.assertTrue(self.issues({"enable": True, "roles": ["printer"]}, "ERROR"))
        cfg = copy.deepcopy(SHIPPED)
        cfg["remote_desktop"] = [True]
        self.assertTrue([i for i in config_check.validate(cfg) if i.level == "ERROR"])

    def test_enabled_for_nobody_is_a_warning(self):
        issues = self.issues({"enable": True, "roles": []})
        self.assertEqual([i.level for i in issues], ["WARN"])

    def test_an_old_style_section_without_roles_still_validates(self):
        self.assertEqual(self.issues({"enable": True}), [])

    def test_a_missing_section_is_fine(self):
        cfg = copy.deepcopy(SHIPPED)
        del cfg["remote_desktop"]
        self.assertEqual(config_check.validate(cfg), [])


# ── the baseline and RDP agree ───────────────────────────────────────────────

class BaselineAgreementTests(unittest.TestCase):
    def test_the_baseline_also_requires_nla_so_the_two_never_disagree(self):
        from infrastructure import security_baseline as sb
        nla = next(s for s in sb.CATALOG if s.id == "rdp-nla")
        self.assertIn(("UserAuthentication", 1), [(i[1], i[3]) for i in nla.items])


class DocsTests(unittest.TestCase):
    def test_the_docs_describe_it(self):
        readme = (cl.PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("### Remote Desktop", readme)
        self.assertIn("Never on the router", readme)


if __name__ == "__main__":
    unittest.main()
