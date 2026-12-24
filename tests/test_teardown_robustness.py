"""
Two things the first live `destroy` of a multi-disk VM found (2026-12-24), reproduced offline:

* Windows PowerShell 5.1 writes an array held in a calculated property as {"value": [...], "Count": n}, so
  teardown crashed reading the three disks of the domain controller, half way through removing the lab;
* a lab VM that was already gone (removed before the crash) left its folder behind, and nothing would ever
  clean it up.  `destroy` is now safe to run again and also removes such a leftover folder.

No Hyper-V, no VMs.
"""
import contextlib
import io
import json
import tempfile
import unittest
import unittest.mock as m
from pathlib import Path

import config_loader as cl
from core import ownership, teardown
from utils import powershell_runner as pr

PDC = cl.get_dc_name()
RTR = cl.get_router_name()


class UnwrapTests(unittest.TestCase):
    def test_the_powershell_5_1_array_shape_becomes_a_list(self):
        self.assertEqual(pr._unwrap_arrays({"value": ["a", "b", "c"], "Count": 3}), ["a", "b", "c"])

    def test_it_works_at_any_depth_and_leaves_everything_else_alone(self):
        data = [{"Name": "x", "Disks": {"value": ["a", "b"], "Count": 2}, "Nested": {"Deep": {"value": ["z"], "Count": 1}},
                 "Plain": ["p", "q"], "Scalar": 5, "Other": {"value": 1, "Count": 2}, "Dict": {"a": 1}}]
        out = pr._unwrap_arrays(data)
        self.assertEqual(out[0]["Disks"], ["a", "b"])
        self.assertEqual(out[0]["Nested"]["Deep"], ["z"])
        self.assertEqual(out[0]["Plain"], ["p", "q"])
        self.assertEqual(out[0]["Scalar"], 5)
        self.assertEqual(out[0]["Other"], {"value": 1, "Count": 2}, "only a real array wrapper is unwrapped")
        self.assertEqual(out[0]["Dict"], {"a": 1})

    def test_run_ps_json_returns_plain_lists(self):
        text = json.dumps([{"Name": PDC, "Owned": True, "Disks": {"value": ["a.vhdx", "b.vhdx", "c.vhdx"], "Count": 3}}])
        with m.patch.object(pr._runner, "run", return_value=text):
            rec = pr.run_ps_json("Get-VM")
        self.assertEqual(rec["Disks"], ["a.vhdx", "b.vhdx", "c.vhdx"])

    def test_a_single_disk_and_no_output_still_work(self):
        with m.patch.object(pr._runner, "run", return_value=json.dumps([{"Disks": "only.vhdx"}])):
            self.assertEqual(pr.run_ps_json("x"), {"Disks": "only.vhdx"})
        with m.patch.object(pr._runner, "run", return_value=""):
            self.assertIsNone(pr.run_ps_json("x"))


class RemoveVmTests(unittest.TestCase):
    def test_a_vm_with_three_disks_is_removed_and_only_its_disks_inside_the_lab_are_deleted(self):
        with tempfile.TemporaryDirectory() as lab, tempfile.TemporaryDirectory() as elsewhere:
            lab, elsewhere = Path(lab), Path(elsewhere)
            (lab / PDC).mkdir()
            inside = [lab / PDC / f"{PDC}{s}.vhdx" for s in ("", "_data1", "_data2")]
            for p in inside:
                p.write_bytes(b"x")
            outside = elsewhere / "not-ours.vhdx"
            outside.write_bytes(b"x")
            rec = {"Name": PDC, "Owned": True, "Disks": [str(p) for p in inside] + [str(outside)]}
            with m.patch.object(teardown, "run_ps_json", return_value=rec), m.patch.object(teardown, "run_ps"), \
                    m.patch.object(teardown, "get_lab_root", return_value=str(lab)), \
                    m.patch.object(ownership, "forget"), m.patch.object(ownership, "assert_inside_project"):
                teardown._remove_vm(PDC)
            self.assertTrue(all(not p.exists() for p in inside))
            self.assertFalse((lab / PDC).exists())
            self.assertTrue(outside.exists(), "a disk outside the lab folder is never deleted")

    def test_a_vm_that_is_not_ours_is_never_removed(self):
        with m.patch.object(teardown, "run_ps_json", return_value={"Name": PDC, "Owned": False, "Disks": []}), \
                m.patch.object(teardown, "run_ps") as run:
            with self.assertRaises(ownership.OwnershipError):
                teardown._remove_vm(PDC)
        run.assert_not_called()


def facts(vms=(), registered=()):
    return {"vms": list(vms), "registered": list(registered), "switches": []}


class LeftoverFolderTests(unittest.TestCase):
    def plan(self, f, folders=()):
        return teardown.build_plan(f, folder_exists=lambda p: Path(p).name in folders)

    def test_a_folder_whose_vm_is_already_gone_is_planned_for_deletion(self):
        plan = self.plan(facts(), folders={PDC})
        self.assertEqual(plan["leftovers"], [PDC])

    def test_a_folder_next_to_a_live_vm_is_not_a_leftover(self):
        plan = self.plan(facts(vms=[{"Name": PDC, "State": "Off", "Owned": True}]), folders={PDC})
        self.assertEqual((plan["vms"], plan["leftovers"]), ([PDC], []))

    def test_a_folder_of_a_vm_that_is_not_ours_is_never_touched(self):
        plan = self.plan(facts(vms=[{"Name": PDC, "State": "Off", "Owned": False}]), folders={PDC})
        self.assertEqual(plan["leftovers"], [])
        self.assertTrue(plan["skipped"])

    def test_a_broken_vm_record_is_reported_not_cleaned(self):
        plan = self.plan(facts(registered=[{"Name": PDC, "Health": 25}]), folders={PDC})
        self.assertEqual((plan["ghosts"], plan["leftovers"]), ([PDC], []))

    def test_only_allowlisted_names_can_be_leftovers(self):
        plan = self.plan(facts(), folders={"OtherLab-DC01", "Documents", "OtherLab-DC"})
        self.assertEqual(plan["leftovers"], [])

    def test_the_plan_shows_it(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            teardown.print_plan(self.plan(facts(), folders={PDC}))
        self.assertIn("delete leftover", out.getvalue())
        self.assertIn(PDC, out.getvalue())


class TeardownWithLeftoversTests(unittest.TestCase):
    PLAN = {"vms": [], "switches": [], "skipped": [], "ghosts": [], "leftovers": [PDC]}

    def run_teardown(self, **kw):
        with m.patch.object(teardown, "build_plan", return_value=dict(self.PLAN)), \
                m.patch.object(teardown, "_remove_leftover") as leftover, m.patch.object(teardown, "_clean_generated") as clean, \
                contextlib.redirect_stdout(io.StringIO()):
            teardown.teardown(**kw)
        return leftover, clean

    def test_leftovers_alone_still_ask_for_confirmation(self):
        leftover, clean = self.run_teardown(input_fn=lambda _: "no")
        leftover.assert_not_called()
        clean.assert_not_called()

    def test_confirmed_leftovers_are_removed(self):
        leftover, clean = self.run_teardown(input_fn=lambda _: ownership.tag())
        leftover.assert_called_once_with(PDC)
        clean.assert_called_once()

    def test_yes_skips_the_question(self):
        leftover, _ = self.run_teardown(assume_yes=True)
        leftover.assert_called_once_with(PDC)

    def test_a_dry_run_removes_nothing(self):
        leftover, clean = self.run_teardown(dry_run=True)
        leftover.assert_not_called()
        clean.assert_not_called()

    def test_a_plan_without_the_key_still_works(self):      # older callers and tests hand-build plans
        plan = {"vms": [RTR], "switches": [], "skipped": [], "ghosts": []}
        with m.patch.object(teardown, "build_plan", return_value=plan), m.patch.object(teardown, "_remove_vm") as rv, \
                m.patch.object(teardown, "_clean_generated"), contextlib.redirect_stdout(io.StringIO()):
            teardown.teardown(assume_yes=True)
        rv.assert_called_once_with(RTR)


class RemoveLeftoverTests(unittest.TestCase):
    def test_it_deletes_only_that_folder_inside_the_lab(self):
        with tempfile.TemporaryDirectory() as lab:
            lab = Path(lab)
            (lab / PDC).mkdir()
            (lab / PDC / "a.vhdx").write_bytes(b"x")
            (lab / RTR).mkdir()
            with m.patch.object(teardown, "get_lab_root", return_value=str(lab)), m.patch.object(ownership, "assert_inside_project"):
                teardown._remove_leftover(PDC)
            self.assertFalse((lab / PDC).exists())
            self.assertTrue((lab / RTR).exists(), "a different lab folder is left alone")

    def test_a_name_outside_the_allowlist_is_refused_before_anything_is_deleted(self):
        with tempfile.TemporaryDirectory() as lab:
            (Path(lab) / "OtherLab-DC01").mkdir()
            with m.patch.object(teardown, "get_lab_root", return_value=lab):
                with self.assertRaises(ownership.OwnershipError):
                    teardown._remove_leftover("OtherLab-DC01")
            self.assertTrue((Path(lab) / "OtherLab-DC01").exists())

    def test_a_folder_outside_the_project_is_refused(self):
        with tempfile.TemporaryDirectory() as lab:
            (Path(lab) / PDC).mkdir()
            with m.patch.object(teardown, "get_lab_root", return_value=lab):      # the temp folder is not inside the project
                with self.assertRaises(ownership.OwnershipError):
                    teardown._remove_leftover(PDC)
            self.assertTrue((Path(lab) / PDC).exists())


if __name__ == "__main__":
    unittest.main()
