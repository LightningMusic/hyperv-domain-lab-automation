"""
Offline tests of the activation step (infrastructure/activation.py) and the messages around it.

Found live on 2026-12-24: a fresh Windows 11 Enterprise Evaluation (26H2, build 26300.9457, the newest
Microsoft publishes) reads as EXPIRED (license status 5, 0xC004F009, no end date) until it activates
online; `slmgr /ato` fixed it (status 1, 90 days).  The tool had called that ISO expired.  No VMs here.
"""
import contextlib
import io
import re
import unittest
import unittest.mock as m

import config_loader as cl
from infrastructure import activation as act
from utils import ps_scripts

ROUTER, DC, WS = cl.get_router_name(), cl.get_dc_name(), cl.get_workstation_name()
GOOD = "license_status=1\ngrace_minutes=129600\nslmgr=Product activated successfully.\n"
BAD = "license_status=5\ngrace_minutes=0\nslmgr=Error: 0xC004F074 The Software Licensing Service reported that the computer could not be activated.\n"


def quiet(fn, *a, **k):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*a, **k)
    return result, out.getvalue()


class ParseTests(unittest.TestCase):
    def test_a_good_answer(self):
        self.assertEqual(act.parse(GOOD), {"status": 1, "grace_minutes": 129600, "message": "Product activated successfully."})

    def test_a_bad_answer_keeps_the_reason(self):
        r = act.parse(BAD)
        self.assertEqual((r["status"], r["grace_minutes"]), (5, 0))
        self.assertIn("0xC004F074", r["message"])

    def test_garbage_and_nothing_are_not_a_crash(self):
        for text in (None, "", "noise", "license_status=abc"):
            self.assertIsNone(act.parse(text)["status"], text)

    def test_describe_says_activated_with_the_days(self):
        self.assertEqual(act.describe(WS, act.parse(GOOD)), f"{WS}: activated (90 days of evaluation)")

    def test_describe_says_why_not(self):
        text = act.describe(WS, act.parse(BAD))
        self.assertIn("NOT activated", text)
        self.assertIn("status 5", text)
        self.assertIn("0xC004F074", text)


class ScriptTests(unittest.TestCase):
    def test_it_only_asks_for_online_activation(self):
        text = ps_scripts.render("guest/activate_windows")
        self.assertIn("slmgr.vbs", text)
        self.assertIn("/ato", text)
        for never in ("/rearm", "/ipk", "/upk", "/cpky", "/ckms", "/skms", "/dti", "/atp", "Remove-", "Restart-", "Stop-"):
            self.assertNotIn(never, text, f"the activation script must never use {never}")

    def test_it_reports_what_the_parser_reads(self):
        text = ps_scripts.render("guest/activate_windows")
        for key in ("license_status=", "grace_minutes=", "slmgr="):
            self.assertIn(key, text)

    def test_it_uses_the_console_host_so_nothing_pops_up_in_the_guest(self):
        self.assertIn("cscript.exe //nologo", ps_scripts.render("guest/activate_windows"))


class ActivateTests(unittest.TestCase):
    def test_a_vm_that_activates_is_ok(self):
        r = act.activate(WS, run=lambda vm, script: GOOD)
        self.assertTrue(r["ok"])
        self.assertEqual(r["vm"], WS)

    def test_a_vm_that_cannot_is_reported_not_raised(self):
        r = act.activate(WS, run=lambda vm, script: BAD)
        self.assertFalse(r["ok"])
        self.assertEqual(r["status"], 5)

    def test_an_unreachable_vm_is_a_result_not_an_exception(self):
        def boom(vm, script):
            raise RuntimeError("PowerShell Direct timed out\nsecond line")
        r = act.activate(WS, run=boom)
        self.assertFalse(r["ok"])
        self.assertIsNone(r["status"])
        self.assertIn("could not run", r["message"])

    def test_the_whole_lab_is_done_in_order_and_one_failure_does_not_stop_the_rest(self):
        asked = []

        def run(vm, script):
            asked.append(vm)
            return BAD if vm == DC else GOOD
        results, text = quiet(act.activate_all, run=run)
        self.assertEqual(asked, [ROUTER, DC, WS])
        self.assertEqual([r["ok"] for r in results], [True, False, True])
        self.assertIn(f"{DC}: NOT activated", text)


class ApplyToLabTests(unittest.TestCase):
    def facts(self, **states):
        states = {ROUTER: "Running", DC: "Running", WS: "Running", **states}
        return {"vms": [{"Name": n, "State": s, "Owned": True} for n, s in states.items() if s]}

    def apply(self, facts, run=lambda vm, s: GOOD):
        asked = []

        def tracked(vm, script):
            asked.append(vm)
            return run(vm, script)
        rc, text = quiet(act.apply_to_lab, facts=facts, run=tracked)
        return rc, text, asked

    def test_every_running_vm_is_activated(self):
        rc, _, asked = self.apply(self.facts())
        self.assertEqual((rc, asked), (0, [ROUTER, DC, WS]))

    def test_a_stopped_vm_is_skipped_with_a_note(self):
        rc, text, asked = self.apply(self.facts(**{WS: "Off"}))
        self.assertEqual((rc, asked), (0, [ROUTER, DC]))
        self.assertIn(f"{WS} is Off", text)

    def test_nothing_running_is_an_error_and_changes_nothing(self):
        rc, text, asked = self.apply(self.facts(**{ROUTER: "Off", DC: "Off", WS: "Off"}))
        self.assertEqual((rc, asked), (1, []))
        self.assertIn("No lab VM is running", text)

    def test_a_vm_that_is_not_ours_is_never_touched(self):
        facts = self.facts()
        facts["vms"][1]["Owned"] = False
        rc, text, asked = self.apply(facts)
        self.assertNotIn(DC, asked)
        self.assertIn("is not owned by this lab", text)

    def test_a_missing_vm_is_skipped(self):
        rc, text, asked = self.apply(self.facts(**{WS: None}))
        self.assertEqual(asked, [ROUTER, DC])
        self.assertIn(f"{WS} does not exist", text)

    def test_a_failed_activation_makes_the_exit_code_nonzero(self):
        rc, _, _ = self.apply(self.facts(), run=lambda vm, s: BAD if vm == WS else GOOD)
        self.assertEqual(rc, 1)


class BuildAndCommandTests(unittest.TestCase):
    def test_the_build_activates_before_it_checks_the_licenses(self):
        import core.environment_builder as eb
        order = m.Mock()
        with m.patch.object(eb, "verify_environment_post"), m.patch.object(eb, "exec_in_vm"), \
                m.patch.object(eb, "gpo_applied", return_value=True), \
                m.patch.object(eb.activation, "activate_all", order.activate), \
                m.patch.object(eb, "license_problems", order.licenses):
            order.licenses.return_value = []
            eb.validate_environment_post()
        self.assertEqual([c[0] for c in order.mock_calls], ["activate", "licenses"])

    def test_the_command_exists_and_goes_to_the_lab(self):
        import main
        self.assertIn("activate", main.DISPATCH)
        with m.patch.object(act, "apply_to_lab", return_value=0) as go:
            quiet(main.run_command, main.build_parser().parse_args(["activate"]))
        go.assert_called_once_with()


class MessageTests(unittest.TestCase):
    def test_the_license_problem_tells_you_to_activate_not_to_find_another_iso(self):
        from core import hyperv_manager as hv
        expired = {"ok": False, "in_grace": False, "status": 5, "grace_minutes": 0, "name": "EnterpriseEval"}
        with m.patch.object(hv, "license_state", return_value=expired):
            problems = hv.license_problems([WS])
        self.assertEqual(len(problems), 1)
        self.assertIn("python main.py activate", problems[0])
        self.assertNotIn("Use a current evaluation ISO", problems[0])

    def test_verify_points_at_activate_and_still_warns_about_the_hourly_shutdown(self):
        from core import verify as v
        expired = {"ok": False, "in_grace": False, "status": 5, "grace_minutes": 0, "name": "EnterpriseEval"}
        with m.patch("core.hyperv_manager.license_state", return_value=expired):
            results = v._license_results([WS])
        self.assertEqual(results[0].status, "FAIL")
        self.assertIn("python main.py activate", results[0].detail)
        self.assertIn("shuts the VM down hourly", results[0].detail)

    def test_the_golden_refusal_no_longer_claims_the_iso_is_expired(self):
        import inspect
        from core import golden
        src = inspect.getsource(golden.build_image)
        self.assertNotIn("the install ISO is expired", src)
        self.assertRegex(src, r"has not activated yet")

    def test_the_install_media_readme_explains_activation(self):
        text = (cl.PROJECT_ROOT / "install_media" / "README.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"slmgr /ato|python main\.py activate")
        self.assertNotRegex(text, re.compile(r"Use a different ISO", re.I))


if __name__ == "__main__":
    unittest.main()
