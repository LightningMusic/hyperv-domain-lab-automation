"""
Offline tests of several labs on one host (core/labs.py, and the per-lab state it relies on).

Every test works in a temporary copy of the project: the config locations, the state folder and the checkpoint
folder are redirected there, so nothing here touches the real labs/, state/ or logs/ (and no Hyper-V is asked).
"""
import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock as m
from pathlib import Path

import config_loader as cl
from core import config_check, golden, labs, ownership, preflight
from utils import checkpoint

REAL_CONFIG = cl.CONFIG_PATH
ROOT = cl.PROJECT_ROOT


def quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = fn(*args, **kwargs)
    return result, out.getvalue()


def without_notes(value):
    """The config minus every key that starts with '_' (those are notes, kept as written)."""
    if isinstance(value, dict):
        return {k: without_notes(v) for k, v in value.items() if not str(k).startswith("_")}
    if isinstance(value, list):
        return [without_notes(v) for v in value]
    return value


class LabsTestCase(unittest.TestCase):
    """A scratch project holding only the default config; the tool's module-level paths point into it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.default = self.root / "ACME_Automation_Steps.json"
        shutil.copyfile(REAL_CONFIG, self.default)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for obj, name, value in [(cl, "PROJECT_ROOT", self.root), (cl, "CONFIG_PATH", self.default),
                                 (cl, "_active_path", self.default), (cl, "_cache", None),
                                 (ownership, "STATE_ROOT", self.root / "state"), (checkpoint, "_PROJECT_ROOT", self.root)]:
            stack.enter_context(m.patch.object(obj, name, value))

    def make(self, lab_id):
        quiet(labs.new_lab, lab_id)
        return self.root / "labs" / f"{lab_id}.json"

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))


class NewLabTests(LabsTestCase):
    def test_a_new_lab_is_a_valid_renamed_copy_of_the_default(self):
        path = self.make("s01")
        cfg = self.read(path)
        self.assertEqual([i for i in config_check.validate(cfg) if i.level == "ERROR"], [])
        self.assertEqual(cfg["hyperv"]["lab_id"], "s01")
        self.assertEqual(cfg["hyperv"]["internal_switch"], "S01Business")
        self.assertEqual([v["name"] for v in cfg["virtual_machines"]][:3], ["S01Rtr01", "S01PDC01", "S01Wks1001"])
        self.assertEqual(cfg["environment"]["domain_name"], "ad.s01.edu")
        self.assertEqual(cfg["environment"]["netbios_name"], "S01")
        self.assertEqual(cfg["dhcp"]["scope_name"], "S01Business")
        self.assertEqual(cfg["dhcp"]["dns_domain"], "ad.s01.edu")
        self.assertIn("\\\\S01PDC01\\", cfg["home_directories"][0]["path"])
        for vm in cfg["virtual_machines"]:
            self.assertEqual(vm["network"], "S01Business")

    def test_nothing_of_the_default_lab_is_left_in_the_new_one(self):
        cfg = without_notes(self.read(self.make("s01")))
        text = json.dumps(cfg)
        for leftover in ("Acme", "ACME", "acme"):
            self.assertNotIn(leftover, text)

    def test_the_new_lab_shares_addresses_but_not_names(self):
        default, new = self.read(self.default), self.read(self.make("s01"))
        self.assertEqual(new["environment"]["network"], default["environment"]["network"])
        self.assertEqual(new["hyperv"]["uplink_switch"], default["hyperv"]["uplink_switch"])
        names = lambda c: {v["name"].casefold() for v in c["virtual_machines"]}
        self.assertFalse(names(default) & names(new))

    def test_a_lab_name_with_a_dash_still_gives_valid_names(self):
        cfg = self.read(self.make("lab-a"))
        self.assertEqual(cfg["virtual_machines"][0]["name"], "LabARtr01")
        self.assertEqual(cfg["environment"]["netbios_name"], "LABA")
        self.assertEqual([i for i in config_check.validate(cfg) if i.level == "ERROR"], [])

    def test_the_longest_lab_name_still_fits_a_computer_name(self):
        cfg = self.read(self.make("student1"))
        self.assertTrue(all(len(v["name"]) <= 15 for v in cfg["virtual_machines"]), [v["name"] for v in cfg["virtual_machines"]])

    def test_renaming_is_a_single_pass(self):
        """A lab id that itself contains 'acme' must not be rewritten again by a later pass."""
        cfg = self.read(self.make("xacme"))
        self.assertEqual(cfg["virtual_machines"][0]["name"], "XacmeRtr01")
        self.assertEqual(cfg["environment"]["domain_name"], "ad.xacme.edu")
        self.assertEqual(cfg["environment"]["netbios_name"], "XACME")

    def test_a_dry_run_writes_nothing(self):
        result, out = quiet(labs.new_lab, "s01", True)
        self.assertEqual(result, 0)
        self.assertIn("S01PDC01", out)
        self.assertIn("Dry run", out)
        self.assertFalse((self.root / "labs").exists())

    def test_an_existing_lab_is_never_overwritten(self):
        path = self.make("s01")
        path.write_text(path.read_text(encoding="utf-8").replace('"cpu": 2', '"cpu": 3'), encoding="utf-8")
        before = path.read_text(encoding="utf-8")
        with self.assertRaises(cl.ConfigError) as caught:
            quiet(labs.new_lab, "s01")
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_bad_lab_names_are_refused_and_nothing_is_written(self):
        for bad in ("", "Bad Name", "../x", "..\\x", "9lab", "toolonglab1", "UPPER-ok?", "a/b", "labs/s01"):
            with self.subTest(name=bad):
                with self.assertRaises(cl.ConfigError):
                    quiet(labs.new_lab, bad)
        self.assertFalse((self.root / "labs").exists())

    def test_the_name_is_lower_cased_not_trusted(self):
        self.assertEqual(self.make("s02").name, "s02.json")
        quiet(labs.new_lab, "S03")
        self.assertTrue((self.root / "labs" / "s03.json").exists())

    def test_the_default_labs_own_id_is_refused_as_a_clash(self):
        with self.assertRaises(cl.ConfigError) as caught:
            quiet(labs.new_lab, "acme")
        self.assertIn("lab id", str(caught.exception))
        self.assertFalse((self.root / "labs").exists())


class ConflictTests(LabsTestCase):
    def edit(self, path, mutate):
        cfg = self.read(path)
        mutate(cfg)
        Path(path).write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def test_two_generated_labs_and_the_default_do_not_clash(self):
        self.make("s01")
        self.make("s02")
        result, out = quiet(labs.show_labs)
        self.assertEqual(result, 0, out)
        self.assertIn("No clashes between labs", out)

    def test_a_shared_vm_name_is_an_error_even_in_another_case(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["virtual_machines"][0].update(name="acmertr01"))
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            errors = [i for i in labs.conflicts_for_active() if i.level == "ERROR"]
        self.assertTrue(any(i.where == "virtual_machines" and "'acmertr01'" in i.message and "lab 'acme'" in i.message
                            for i in errors), errors)

    def test_a_shared_switch_is_an_error(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["hyperv"].update(internal_switch="AcmeBusiness"))
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            errors = [i for i in labs.conflicts_for_active() if i.level == "ERROR"]
        self.assertTrue(any(i.where == "hyperv.internal_switch" for i in errors), errors)

    def test_a_shared_lab_id_is_an_error(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["hyperv"].update(lab_id="acme"))
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            errors = [i for i in labs.conflicts_for_active() if i.level == "ERROR"]
        self.assertTrue(any(i.where == "hyperv.lab_id" and "acme" in i.message for i in errors), errors)

    def test_the_file_name_must_match_the_lab_id(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["hyperv"].update(lab_id="s09"))
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            errors = [i for i in labs.conflicts_for_active() if i.level == "ERROR"]
        self.assertTrue(any("file name" in i.message for i in errors), errors)

    def test_the_default_lab_alone_has_no_conflicts(self):
        self.assertEqual(labs.conflicts_for_active(), [])

    def test_an_unreadable_lab_file_is_a_warning_not_a_crash(self):
        (self.root / "labs").mkdir()
        (self.root / "labs" / "broken.json").write_text("{ not json", encoding="utf-8")
        issues = labs.conflicts_for_active()
        self.assertEqual([i.level for i in issues], ["WARN"])
        result, out = quiet(labs.show_labs)
        self.assertIn("UNREADABLE", out)
        self.assertEqual(result, 0)

    def test_files_that_start_with_an_underscore_are_notes_not_labs(self):
        (self.root / "labs").mkdir()
        (self.root / "labs" / "_template.json").write_text("{ not json", encoding="utf-8")
        self.assertEqual([p.name for p in labs.config_paths()], ["ACME_Automation_Steps.json"])

    def test_the_listing_reports_a_clash_and_fails(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["virtual_machines"][1].update(name="AcmePDC01"))
        result, out = quiet(labs.show_labs)
        self.assertEqual(result, 1)
        self.assertIn("AcmePDC01", out)
        self.assertIn("clash", out)

    def test_validate_and_preflight_both_see_the_clash(self):
        path = self.make("s01")
        self.edit(path, lambda c: c["hyperv"].update(internal_switch="AcmeBusiness"))
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            self.assertTrue(any(i.level == "ERROR" for i in labs.issues_for_active()))
            check = preflight.check_config()
        self.assertEqual(check.status, "FAIL")
        self.assertIn("switch", check.detail)


class ListingTests(LabsTestCase):
    def test_the_listing_shows_every_lab_marks_the_active_one_and_adds_up_the_memory(self):
        self.make("s01")
        result, out = quiet(labs.show_labs)
        self.assertEqual(result, 0)
        for needle in ("acme", "(default)", "s01", "labs/s01.json", "S01Rtr01", "AcmeRtr01"):
            self.assertIn(needle, out)
        self.assertRegex(out, r"\* acme")                     # the default lab is the active one here
        self.assertIn("All 2 labs running together need 20 GB", out)      # 2 x (2 + 4 + 4) = 20, from the standard profile

    def test_a_lab_that_is_built_says_so(self):
        path = self.make("s01")
        with m.patch.object(cl, "_active_path", path), m.patch.object(cl, "_cache", None):
            ownership.record("vm", "S01Rtr01")
        result, out = quiet(labs.show_labs)
        self.assertIn("1 VM(s) recorded as built", out)
        self.assertIn("not built", out)                       # the default lab has no manifest here

    def test_a_single_lab_prints_no_total(self):
        result, out = quiet(labs.show_labs)
        self.assertNotIn("running together", out)


class SeparationTests(LabsTestCase):
    """What keeps one lab's files and Hyper-V objects away from another's."""

    def as_lab(self, lab_id):
        path = self.root / "labs" / f"{lab_id}.json"
        stack = contextlib.ExitStack()
        stack.enter_context(m.patch.object(cl, "_active_path", path))
        stack.enter_context(m.patch.object(cl, "_cache", None))
        return stack

    def test_the_default_lab_keeps_its_long_standing_paths(self):
        self.assertEqual(cl.lab_subdir(), "")
        self.assertEqual(ownership.manifest_file(), self.root / "state" / "manifest.json")
        self.assertEqual(checkpoint.checkpoint_file(), self.root / "logs" / "deployment_state.json")

    def test_another_lab_has_its_own_state_and_checkpoint(self):
        self.make("s01")
        with self.as_lab("s01"):
            self.assertEqual(cl.lab_subdir(), "s01")
            self.assertEqual(ownership.manifest_file(), self.root / "state" / "s01" / "manifest.json")
            self.assertEqual(checkpoint.checkpoint_file(), self.root / "logs" / "s01" / "deployment_state.json")

    def test_a_manifest_entry_of_one_lab_is_invisible_to_the_other(self):
        self.make("s01")
        ownership.record("vm", "AcmeRtr01")
        with self.as_lab("s01"):
            ownership.record("vm", "S01Rtr01")
            self.assertEqual(set(ownership.entries()), {"vm:S01Rtr01"})
        self.assertEqual(set(ownership.entries()), {"vm:AcmeRtr01"})

    def test_clearing_one_labs_manifest_leaves_the_other(self):
        self.make("s01")
        ownership.record("vm", "AcmeRtr01")
        with self.as_lab("s01"):
            ownership.record("vm", "S01Rtr01")
            ownership.clear()
            self.assertEqual(ownership.entries(), {})
        self.assertEqual(set(ownership.entries()), {"vm:AcmeRtr01"})

    def test_a_build_checkpoint_of_one_lab_does_not_skip_a_step_of_another(self):
        self.make("s01")
        checkpoint.mark_completed("VM Deployment")
        with self.as_lab("s01"):
            self.assertFalse(checkpoint.is_completed("VM Deployment"))
            checkpoint.mark_completed("Validation")
            checkpoint.reset_state()
        self.assertTrue(checkpoint.is_completed("VM Deployment"))
        self.assertFalse(checkpoint.is_completed("Validation"))

    def test_each_lab_has_its_own_tag_and_secrets_file(self):
        self.make("s01")
        self.assertEqual(ownership.tag(), "hvlab:acme")
        with self.as_lab("s01"):
            self.assertEqual(ownership.tag(), "hvlab:s01")
            self.assertTrue(ownership.is_ours("hvlab:s01 kind=vm tool=x"))
            self.assertFalse(ownership.is_ours("hvlab:acme kind=vm tool=x"))
            from core import credentials
            self.assertEqual(credentials.store_path().name, "s01.json")

    def test_a_lab_may_not_touch_the_others_vms_or_switch(self):
        self.make("s01")
        with self.as_lab("s01"):
            ownership.assert_vm_allowed("S01Rtr01")
            ownership.assert_switch_allowed("S01Business")
            for foreign in ("AcmeRtr01", "AcmePDC01", "AcmeWks1001"):
                with self.assertRaises(ownership.OwnershipError):
                    ownership.assert_vm_allowed(foreign)
            with self.assertRaises(ownership.OwnershipError):
                ownership.assert_switch_allowed("AcmeBusiness")
        with self.assertRaises(ownership.OwnershipError):
            ownership.assert_vm_allowed("S01Rtr01")

    def test_the_golden_work_vms_are_named_per_lab(self):
        self.make("s01")
        default_names = set(golden.vm_names())
        with self.as_lab("s01"):
            self.assertFalse(default_names & set(golden.vm_names()))

    def test_a_lab_id_that_could_be_a_path_is_never_used_as_a_folder(self):
        self.make("s01")
        path = self.root / "labs" / "s01.json"
        cfg = self.read(path)
        cfg["hyperv"]["lab_id"] = "..\\..\\evil"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        with self.as_lab("s01"):
            with self.assertRaises(cl.ConfigError):
                cl.lab_subdir()
            with self.assertRaises(cl.ConfigError):
                ownership.manifest_file()

    def test_a_golden_image_in_use_is_checked_across_every_lab(self):
        """The golden folder is shared, so 'is anything built on this image' must see other labs' VMs too."""
        seen = {}

        def fake_run_ps(script, **_):
            seen["script"] = script
            return "S01PDC01\n"
        with m.patch.object(golden, "run_ps", fake_run_ps), m.patch.object(golden, "vhd_path", return_value=Path(__file__)):
            self.assertEqual(golden.children("server-core"), ["S01PDC01"])
        pattern = re.search(r"-match '([^']+)'", seen["script"]).group(1)
        for note in ("hvlab:acme kind=vm tool=x", "hvlab:s01 kind=vm", "hvlab:lab-a"):
            self.assertRegex(note, pattern)
        for note in ("", "hvlab:", "somebody else's VM", "xhvlab:acme", "hvlab:acme_x"):
            self.assertIsNone(re.match(pattern, note), note)

    def test_everything_that_changes_or_deletes_still_uses_this_labs_tag_only(self):
        self.assertIn("hvlab:acme", ownership.ps_owned())
        self.assertNotIn("[a-z]", ownership.ps_owned())
        self.assertIn("[a-z]", ownership.ps_tool_owned())


class SelectionTests(LabsTestCase):
    def test_no_flag_means_the_default_lab(self):
        self.assertEqual(cl.selection_path(), self.default)

    def test_a_lab_name_finds_its_file(self):
        path = self.make("s01")
        self.assertEqual(cl.selection_path(lab="s01"), path)
        self.assertEqual(cl.selection_path(lab="S01"), path)

    def test_the_default_labs_own_id_selects_the_default_config(self):
        self.assertEqual(cl.selection_path(lab="acme"), self.default)

    def test_an_unknown_lab_is_explained(self):
        with self.assertRaises(cl.ConfigError) as caught:
            cl.selection_path(lab="nosuch")
        text = str(caught.exception)
        self.assertIn("nosuch", text)
        self.assertIn("main.py labs", text)

    def test_a_lab_name_cannot_be_a_path(self):
        for bad in ("../x", "labs/s01", "s01.json", "a b"):
            with self.subTest(lab=bad):
                with self.assertRaises(cl.ConfigError):
                    cl.selection_path(lab=bad)

    def test_an_empty_flag_is_no_flag(self):
        self.assertEqual(cl.selection_path(lab=""), self.default)
        self.assertEqual(cl.selection_path(config=""), self.default)

    def test_lab_and_config_together_are_refused(self):
        with self.assertRaises(cl.ConfigError):
            cl.selection_path(lab="s01", config="labs/s01.json")

    def test_a_config_must_be_inside_the_project(self):
        outside = Path(tempfile.gettempdir()).resolve() / "outside_lab.json"
        with self.assertRaises(cl.ConfigError) as caught:
            cl.selection_path(config=str(outside))
        self.assertIn("outside the project", str(caught.exception))

    def test_a_missing_config_file_is_reported(self):
        with self.assertRaises(FileNotFoundError):
            cl.selection_path(config="labs/none.json")

    def test_select_switches_the_active_config_and_the_cache(self):
        path = self.make("s01")
        self.assertEqual(cl.get_lab_id(), "acme")
        cl.select(lab="s01")
        self.assertEqual(cl.active_config_path(), path)
        self.assertEqual(cl.get_lab_id(), "s01")
        self.assertEqual(cl.get_internal_switch(), "S01Business")
        self.assertEqual([v["name"] for v in cl.get_vms()][:1], ["S01Rtr01"])
        cl.select()
        self.assertEqual(cl.get_lab_id(), "acme")

    def test_reading_another_lab_for_a_moment_restores_the_active_one(self):
        path = self.make("s01")
        with cl.using(path):
            self.assertEqual(cl.get_lab_id(), "s01")
        self.assertEqual(cl.get_lab_id(), "acme")
        self.assertEqual(cl.active_config_path(), self.default)


class CommandLineTests(unittest.TestCase):
    """The real main.py, in a child process: the lab must be chosen before the tool's modules are imported."""

    def run_main(self, argv, tail=""):
        code = f"import sys; sys.argv = ['main.py'] + {argv!r}\nimport main\n{tail}"
        return subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)

    def test_an_unknown_lab_stops_at_once_with_a_plain_message(self):
        r = self.run_main(["--lab", "nosuch", "status"])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("nosuch", r.stdout)
        self.assertIn("main.py labs", r.stdout)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_bad_lab_name_stops_at_once(self):
        r = self.run_main(["--lab", "../x", "status"])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_the_default_lab_can_be_named(self):
        r = self.run_main(["--lab", "acme"], "import config_loader as c; print(c.get_lab_id(), c.is_default_config())")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("acme True", r.stdout)

    def test_without_a_flag_the_default_lab_is_used(self):
        r = self.run_main([], "import config_loader as c; print(c.is_default_config())")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("True", r.stdout)

    def test_both_flags_together_are_refused(self):
        r = self.run_main(["--lab", "acme", "--config", "ACME_Automation_Steps.json", "labs"])
        self.assertNotEqual(r.returncode, 0)

    def test_the_new_commands_and_flags_are_there(self):
        import main
        self.assertIn("labs", main.DISPATCH)
        self.assertIn("new-lab", main.DISPATCH)
        opts = main.build_parser().parse_args(["new-lab", "s01", "--dry-run"])
        self.assertEqual((opts.command, opts.name, opts.dry_run), ("new-lab", "s01", True))
        opts = main.build_parser().parse_args(["--lab", "s01", "build"])
        self.assertEqual((opts.lab, opts.command), ("s01", "build"))

    def test_a_session_cannot_switch_to_another_lab(self):
        """Interactive mode: modules already hold this lab's names, so a second --lab is refused, not half-applied."""
        import main
        opts = main.build_parser().parse_args(["status", "--lab", "s77"])
        with m.patch.object(cl, "selection_path", return_value=cl.PROJECT_ROOT / "labs" / "s77.json"), \
                m.patch.dict(main.DISPATCH, {"status": lambda o: self.fail("the command must not run")}):
            result, out = quiet(main.run_command, opts)
        self.assertEqual(result, 1)
        self.assertIn("One session, one lab", out)

    def test_naming_the_lab_the_session_already_works_on_is_fine(self):
        import main
        opts = main.build_parser().parse_args(["labs", "--lab", "acme"])
        with m.patch.dict(main.DISPATCH, {"labs": lambda o: 0}):
            result, _ = quiet(main.run_command, opts)
        self.assertEqual(result, 0)


class DocumentationTests(unittest.TestCase):
    def text(self, name):
        return (ROOT / name).read_text(encoding="utf-8")

    def test_the_readme_explains_how_to_run_several_labs(self):
        readme = self.text("README.md")
        for needle in ("new-lab", "--lab", "python main.py labs", "labs/<lab>.json"):
            self.assertIn(needle, readme)

    def test_main_lists_the_new_commands(self):
        import main
        for needle in ("labs ", "new-lab NAME", "--lab NAME"):
            self.assertIn(needle, main.__doc__)

    def test_lab_configs_are_not_committed(self):
        lines = [ln.strip() for ln in self.text(".gitignore").splitlines()]
        self.assertIn("labs/", lines)


if __name__ == "__main__":
    unittest.main()
