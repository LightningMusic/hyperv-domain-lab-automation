"""
Switch ownership survives a host reboot.

Found live: after the host rebooted, the lab's VMs still carried their ownership note but the
Private switch's note was gone, so preflight refused to build and `destroy` would have left
the switch behind.  A switch is now ours if it has the note OR its GUID is one the manifest
recorded when we created it; `doctor` can re-adopt an older, untagged one when it is provably ours.
"""
import unittest
import unittest.mock as m

import config_loader as cl
from core import ownership, preflight, teardown
import core.hyperv_manager as hv

GUID = "b3f899ff-e2a7-4369-8940-638e8d543714"
OTHER = "11111111-2222-3333-4444-555555555555"
NAME = cl.get_internal_switch()


def manifest(**resources):
    return m.patch.object(ownership, "entries", return_value=resources)


class OwnershipExpressionTests(unittest.TestCase):
    def test_known_ids_come_from_the_manifest_only(self):
        with manifest(**{f"switch:{NAME}": {"id": GUID.upper()}, "vm:AcmeRtr01": {"id": OTHER}}):
            self.assertEqual(ownership.known_switch_ids(), [GUID])      # lower-cased, switches only

    def test_malformed_or_hostile_ids_are_ignored_not_embedded(self):
        bad = {"switch:a": {"id": "x'); Remove-VMSwitch * -Force; ('"}, "switch:b": {"id": "not-a-guid"}, "switch:c": {}}
        with manifest(**bad):
            self.assertEqual(ownership.known_switch_ids(), [])
            expr = ownership.ps_switch_owned()
            self.assertNotIn("Remove-VMSwitch", expr)
            self.assertNotIn("-in", expr)          # nothing to match on: tag only

    def test_expression_uses_tag_or_recorded_guid(self):
        with manifest(**{f"switch:{NAME}": {"id": GUID}}):
            expr = ownership.ps_switch_owned("$s")
        self.assertIn(f"'{GUID}'", expr)
        self.assertIn("$s.Notes -match", expr)
        self.assertIn("-or", expr)

    def test_without_recorded_ids_it_is_the_tag_test_only(self):
        with manifest():
            self.assertEqual(ownership.ps_switch_owned(), ownership.ps_owned())


class HostScriptTests(unittest.TestCase):
    def capture(self, fn):
        seen = []
        with manifest(**{f"switch:{NAME}": {"id": GUID}}), \
             m.patch.object(preflight, "run_ps_json", side_effect=lambda s, **k: seen.append(s) or {}), \
             m.patch.object(teardown, "run_ps_json", side_effect=lambda s, **k: seen.append(s) or None):
            fn()
        return seen

    def test_host_facts_uses_the_switch_test_for_switches_only(self):
        script = self.capture(preflight.host_facts)[0]
        self.assertNotIn("__", script)
        sw_line = [ln for ln in script.splitlines() if "$switches" in ln or "Type = " in ln]
        self.assertTrue(any(GUID in ln for ln in sw_line), "switch ownership must consider the recorded GUID")
        vm_line = [ln for ln in script.splitlines() if "State = " in ln]
        self.assertFalse(any(GUID in ln for ln in vm_line), "VMs are owned by note only")

    def test_generated_host_scripts_are_valid_powershell(self):
        from tests.test_powershell_syntax import syntax_errors
        scripts = self.capture(preflight.host_facts) + self.capture(teardown._switch_adoption_facts)
        self.assertEqual(len(scripts), 2)
        for s in scripts:
            self.assertEqual(syntax_errors(s), [], s[:120])


class CreateSwitchTests(unittest.TestCase):
    def test_new_switch_records_its_guid(self):
        recorded = {}
        with m.patch.object(hv, "_switch_record", return_value=None), \
             m.patch.object(hv, "run_ps", return_value=f"{GUID.upper()}\n"), \
             m.patch.object(hv.ownership, "record", side_effect=lambda k, n, **i: recorded.update({(k, n): i})):
            hv.create_lab_switch()
        self.assertEqual(recorded[("switch", NAME)]["id"], GUID)          # lower-cased GUID is what gets stored

    def test_existing_switch_owned_only_by_guid_gets_its_note_back(self):
        calls, recorded = [], {}
        existing = {"Name": NAME, "SwitchType": "Private", "Id": GUID, "Owned": True}
        with m.patch.object(hv, "_switch_record", return_value=existing), \
             m.patch.object(hv, "run_ps", side_effect=lambda c, **k: calls.append(c)), \
             m.patch.object(hv.ownership, "record", side_effect=lambda k, n, **i: recorded.update({(k, n): i})):
            hv.create_lab_switch()
        self.assertTrue(any("Set-VMSwitch" in c and "-Notes" in c for c in calls))
        self.assertEqual(recorded[("switch", NAME)]["id"], GUID)

    def test_a_foreign_switch_with_our_name_is_still_refused(self):
        with m.patch.object(hv, "_switch_record", return_value={"Name": NAME, "SwitchType": "Private", "Id": OTHER, "Owned": False}), \
             m.patch.object(hv, "run_ps") as rp:
            with self.assertRaises(ownership.OwnershipError):
                hv.create_lab_switch()
            rp.assert_not_called()


def info(**over):
    base = {"Id": GUID, "Type": "Private", "Owned": False,
            "Vms": [{"Name": "AcmeRtr01", "Owned": True}, {"Name": "AcmePDC01", "Owned": True}]}
    base.update(over)
    return base


class AdoptionPlanTests(unittest.TestCase):
    def test_adopts_a_private_switch_whose_vms_are_all_ours(self):
        ok, why = teardown.plan_switch_adoption(info())
        self.assertTrue(ok)
        self.assertIn("AcmeRtr01", why)

    def test_refusals(self):
        cases = {
            "missing": (None, "no such switch"),
            "already ours": (info(Owned=True), "already owned"),
            "not private": (info(Type="Internal"), "not the Private"),
            "nothing attached": (info(Vms=[]), "no evidence"),
            "foreign vm attached": (info(Vms=[{"Name": "AcmeRtr01", "Owned": True}, {"Name": "OtherLab-DC", "Owned": False}]),
                                    "OtherLab-DC"),
        }
        for label, (data, text) in cases.items():
            ok, why = teardown.plan_switch_adoption(data)
            self.assertFalse(ok, label)
            self.assertIn(text, why, label)


class AdoptFlowTests(unittest.TestCase):
    def run_adopt(self, facts, answer="yes", assume_yes=False):
        calls, recorded = [], {}
        with m.patch.object(teardown, "_switch_adoption_facts", return_value=facts), \
             m.patch.object(teardown, "run_ps", side_effect=lambda c, **k: calls.append(c)), \
             m.patch.object(teardown.ownership, "record", side_effect=lambda k, n, **i: recorded.update({(k, n): i})):
            done = teardown.adopt_untagged_switch(assume_yes=assume_yes, input_fn=lambda _: answer)
        return done, calls, recorded

    def test_confirmed_adoption_retags_and_records_the_guid(self):
        done, calls, rec = self.run_adopt(info())
        self.assertTrue(done)
        self.assertTrue(any("Set-VMSwitch" in c for c in calls))
        self.assertEqual(rec[("switch", NAME)]["id"], GUID)

    def test_wrong_answer_changes_nothing(self):
        done, calls, rec = self.run_adopt(info(), answer="no")
        self.assertEqual((done, calls, rec), (False, [], {}))

    def test_yes_flag_skips_the_question(self):
        done, _, _ = self.run_adopt(info(), answer="never asked", assume_yes=True)
        self.assertTrue(done)

    def test_refused_plan_never_touches_anything(self):
        done, calls, rec = self.run_adopt(info(Vms=[{"Name": "OtherLab-DC", "Owned": False}]), assume_yes=True)
        self.assertEqual((done, calls, rec), (False, [], {}))

    def test_single_vm_object_from_json_is_handled(self):
        done, _, _ = self.run_adopt(info(Vms={"Name": "AcmeRtr01", "Owned": True}), assume_yes=True)
        self.assertTrue(done)


if __name__ == "__main__":
    unittest.main()
