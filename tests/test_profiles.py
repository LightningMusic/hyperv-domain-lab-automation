"""
Offline tests of the resource profiles (core/profiles.py, and the profile parts of config_loader,
config_check, preflight, verify and main): a small-RAM way to run the same lab.  No Hyper-V, no VMs.
"""
import contextlib
import copy
import io
import re
import unittest
import unittest.mock as m

import config_loader as cl
from core import config_check, ownership, preflight, profiles, verify
from utils import ps_scripts

SHIPPED = copy.deepcopy(cl.load_config())


def cfg_with(**over):
    """The shipped config with a known pair of profiles (numbers below are exact), plus any overrides."""
    cfg = copy.deepcopy(SHIPPED)
    cfg["preflight"]["ram_headroom_gb"] = 8
    cfg["resource_profile"] = "standard"
    cfg["resource_profiles"] = {
        "standard": {"description": "As listed."},
        "small": {"description": "Small.", "ram_gb": {"router": 1, "domain_controller": 2, "workstation": 4, "storage": 2},
                  "ram_headroom_gb": 3},
    }
    cfg.update(over)
    return cfg


class ProfileTestCase(unittest.TestCase):
    """Runs against cfg_with() and always puts the --profile override back."""
    config = None

    def setUp(self):
        cfg = self.config or cfg_with()
        p = m.patch.object(cl, "load_config", return_value=cfg)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(cl.set_profile_override, None)

    def vm(self, role):
        return cl.get_vm_by_role(role)


# Names of the three lab VMs and the host facts for them, in the shape host_facts() returns.
NAMES = [v["name"] for r in profiles.ROLES for v in [cl.get_vm_by_role(r)]]
ROUTER, DC, WS = NAMES


def vm_fact(name, gb=None, cap=None, state="Off", owned=True, dynamic=True):
    f = {"Name": name, "State": state, "Owned": owned, "DynamicMemory": dynamic}
    if gb is not None:
        f["StartupGB"], f["MaxGB"] = gb, gb if cap is None else cap
    return f


def lab_facts(sizes, free=40.0, **kw):
    """sizes: {name: GB} -> facts for those VMs, each Dynamic Memory with startup = cap = GB."""
    return {"freeMemGB": free, "vms": [vm_fact(n, g, **kw) for n, g in sizes.items()]}


STANDARD_SIZES = {ROUTER: 2, DC: 4, WS: 4}
SMALL_SIZES = {ROUTER: 1, DC: 2, WS: 4}


# ── config_loader ────────────────────────────────────────────────────────────

class LoaderTests(ProfileTestCase):
    def test_standard_is_the_vms_exactly_as_listed(self):
        self.assertEqual(cl.get_vms(), cl.get_base_vms())
        self.assertEqual(cl.get_preflight_config()["ram_headroom_gb"], 8)

    def test_a_profile_replaces_ram_per_role_and_nothing_else(self):
        cl.set_profile_override("small")
        sizes = {v["role"]: v["ram_gb"] for v in cl.get_vms()}
        self.assertEqual(sizes, {"router": 1, "domain_controller": 2, "workstation": 4, "storage": 2})
        for small, base in zip(cl.get_vms(), cl.get_base_vms()):
            self.assertEqual({k: v for k, v in small.items() if k != "ram_gb"},
                             {k: v for k, v in base.items() if k != "ram_gb"})

    def test_the_configured_vms_are_never_changed_by_a_profile(self):
        before = copy.deepcopy(cl.get_base_vms())
        cl.set_profile_override("small")
        cl.get_vms()
        self.assertEqual(cl.get_base_vms(), before)
        self.assertEqual(cl.get_base_vms()[1]["ram_gb"], 4)

    def test_everything_that_reads_vms_follows_the_profile(self):
        cl.set_profile_override("small")
        self.assertEqual(self.vm("domain_controller")["ram_gb"], 2)

    def test_the_profile_may_set_the_host_reserve(self):
        cl.set_profile_override("small")
        self.assertEqual(cl.get_preflight_config()["ram_headroom_gb"], 3)
        self.assertEqual(cl.get_ram_headroom_gb("standard"), 8)

    def test_a_profile_without_a_reserve_inherits_preflights(self):
        cl.load_config()["resource_profiles"]["small"].pop("ram_headroom_gb")
        cl.set_profile_override("small")
        self.assertEqual(cl.get_preflight_config()["ram_headroom_gb"], 8)

    def test_the_config_picks_the_profile_and_the_flag_beats_it(self):
        cl.load_config()["resource_profile"] = "small"
        self.assertEqual(cl.get_resource_profile_name(), "small")
        self.assertEqual(self.vm("router")["ram_gb"], 1)
        cl.set_profile_override("standard")
        self.assertEqual(self.vm("router")["ram_gb"], 2)
        cl.set_profile_override(None)
        self.assertEqual(cl.get_resource_profile_name(), "small")

    def test_an_unknown_profile_is_refused_and_the_current_one_kept(self):
        cl.set_profile_override("small")
        with self.assertRaises(cl.ConfigError) as ctx:
            cl.set_profile_override("huge")
        self.assertIn("standard, small", str(ctx.exception))
        self.assertEqual(cl.get_resource_profile_name(), "small")

    def test_a_config_without_any_profiles_still_works(self):
        cfg = cfg_with()
        del cfg["resource_profiles"], cfg["resource_profile"]
        with m.patch.object(cl, "load_config", return_value=cfg):
            self.assertEqual(cl.get_resource_profile_name(), "standard")
            self.assertEqual(cl.get_vms(), cfg["virtual_machines"])
            self.assertEqual(list(cl.get_resource_profiles()), ["standard"])

    def test_notes_in_the_profile_section_are_not_profiles(self):
        cl.load_config()["resource_profiles"]["_note"] = "words"
        self.assertEqual(list(cl.get_resource_profiles()), ["standard", "small"])

    def test_apply_profile_is_pure(self):
        vms = [{"name": "A", "role": "router", "ram_gb": 2}, {"name": "B", "role": "storage", "ram_gb": 4}]
        keep = copy.deepcopy(vms)
        out = cl.apply_profile(vms, {"ram_gb": {"router": 1}})
        self.assertEqual([v["ram_gb"] for v in out], [1, 4])
        self.assertEqual(vms, keep)
        self.assertIs(cl.apply_profile(vms, {}), vms)


# ── what a profile needs ─────────────────────────────────────────────────────

class SummaryTests(ProfileTestCase):
    def test_the_numbers(self):
        std, small = {s["name"]: s for s in profiles.summaries()}["standard"], {s["name"]: s for s in profiles.summaries()}["small"]
        self.assertEqual((std["vm_gb"], std["headroom_gb"], std["need_gb"]), (10, 8, 18))
        self.assertEqual((small["vm_gb"], small["headroom_gb"], small["need_gb"]), (7, 3, 10))

    def test_only_the_three_lab_vms_count_not_the_storage_server(self):
        self.assertEqual([r["role"] for r in profiles.lab_rows("small")], list(profiles.ROLES))

    def test_the_most_comfortable_profile_is_listed_first_and_the_active_one_marked(self):
        items = profiles.summaries()
        self.assertEqual([s["name"] for s in items], ["standard", "small"])
        self.assertEqual([s["active"] for s in items], [True, False])
        cl.set_profile_override("small")
        self.assertEqual([s["active"] for s in profiles.summaries()], [False, True])

    def test_recommend_picks_the_largest_that_fits(self):
        items = profiles.summaries()
        self.assertEqual(profiles.recommend(items, 20), "standard")
        self.assertEqual(profiles.recommend(items, 18), "standard")
        self.assertEqual(profiles.recommend(items, 12), "small")
        self.assertEqual(profiles.recommend(items, 10), "small")
        self.assertIsNone(profiles.recommend(items, 9.9))
        self.assertIsNone(profiles.recommend(items, None))

    def test_the_table_says_what_fits(self):
        items = {s["name"]: s for s in profiles.summaries()}
        std = "\n".join(profiles.format_summary(items["standard"], 12.0))
        small = "\n".join(profiles.format_summary(items["small"], 12.0))
        self.assertIn("needs 18 GB free", std)
        self.assertIn("short by 6.0 GB", std)
        self.assertIn("2 GB router + 4 GB domain controller + 4 GB workstation = 10 GB, + 8 GB for the host", std)
        self.assertIn("fits now", small)
        self.assertNotIn("fits now", "\n".join(profiles.format_summary(items["small"], None)))

    def test_show_profiles_prints_a_table_and_a_recommendation_without_changing_anything(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), m.patch("core.profiles.run_ps") as run:
            rc = profiles.show_profiles({"freeMemGB": 12.0, "vms": []})
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("The most comfortable profile that fits is 'small'", text)
        self.assertIn("* standard", text)
        run.assert_not_called()

    def test_show_profiles_still_works_when_the_host_cannot_be_read(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), m.patch("core.preflight.host_facts", side_effect=RuntimeError("no Hyper-V")):
            self.assertEqual(profiles.show_profiles(), 0)
        self.assertIn("small", out.getvalue())
        self.assertNotIn("Free RAM now", out.getvalue())

    def test_show_profiles_says_when_the_built_lab_is_not_the_active_size(self):
        out = io.StringIO()
        cl.set_profile_override("small")
        with contextlib.redirect_stdout(out):
            profiles.show_profiles(lab_facts(STANDARD_SIZES, free=30))
        self.assertIn("differs from the 'small' profile", out.getvalue())
        self.assertIn("python main.py resize", out.getvalue())


class ShippedProfileTests(unittest.TestCase):
    """The profiles that ship in ACME_Automation_Steps.json, not the synthetic ones."""

    def tearDown(self):
        cl.set_profile_override(None)

    def test_the_shipped_config_is_clean_with_its_profiles(self):
        self.assertEqual(config_check.validate(SHIPPED), [])

    def test_the_small_profile_really_is_smaller_and_fits_a_normal_pc(self):
        items = {s["name"]: s for s in profiles.summaries()}
        self.assertLess(items["small"]["need_gb"], items["standard"]["need_gb"])
        self.assertLessEqual(items["small"]["need_gb"], 12)

    def test_every_shipped_profile_respects_the_os_minimums(self):
        for name in cl.get_resource_profiles():
            for row in profiles.lab_rows(name):
                self.assertGreaterEqual(row["ram_gb"], config_check.MIN_RAM_GB[row["role"]], (name, row))

    def test_the_standard_profile_changes_nothing(self):
        self.assertEqual(cl.apply_profile(cl.get_base_vms(), cl.get_resource_profile("standard")), cl.get_base_vms())


# ── existing VMs against a profile ───────────────────────────────────────────

class SizingTests(ProfileTestCase):
    def test_sized_for_wants_dynamic_memory_with_startup_and_cap_equal(self):
        self.assertTrue(profiles.sized_for(vm_fact("x", 2), 2))
        self.assertFalse(profiles.sized_for(vm_fact("x", 4), 2))
        self.assertFalse(profiles.sized_for(vm_fact("x", 2, cap=1024), 2), "an uncapped VM is not sized")
        self.assertFalse(profiles.sized_for(vm_fact("x", 2, dynamic=False), 2))
        self.assertFalse(profiles.sized_for(vm_fact("x"), 2), "unknown is not 'sized'")

    def test_an_existing_vm_counts_at_its_real_size_a_new_one_at_the_configs(self):
        facts = lab_facts({DC: 4})
        want = {"name": DC, "ram_gb": 2}
        self.assertEqual(profiles.configured_gb(facts, want), 4.0)
        self.assertEqual(profiles.configured_gb(facts, {"name": WS, "ram_gb": 4}), 4.0)
        self.assertEqual(profiles.configured_gb({"vms": [vm_fact(DC)]}, want), 2.0, "no figure -> the config's")

    def test_differences_are_described_in_plain_words(self):
        cl.set_profile_override("small")
        diffs = profiles.size_differences(lab_facts(STANDARD_SIZES), profiles.lab_rows())
        self.assertEqual(len(diffs), 2)                                  # the workstation is 4 GB either way
        self.assertTrue(any(DC in d and "has 4 GB" in d and "wants 2 GB" in d for d in diffs), diffs)
        capped = profiles.size_differences(lab_facts({DC: 2}), [{"name": DC, "role": "domain_controller", "ram_gb": 2}])
        self.assertEqual(capped, [])
        uncapped = {"vms": [vm_fact(DC, 2, cap=1048576)]}
        self.assertIn("no 2 GB memory cap", profiles.size_differences(uncapped, [{"name": DC, "ram_gb": 2}])[0])

    def test_a_vm_that_does_not_exist_yet_is_not_a_difference(self):
        self.assertEqual(profiles.size_differences({"vms": []}, profiles.lab_rows()), [])

    def test_the_ram_hint_names_oversized_vms_and_a_profile_that_would_fit(self):
        cl.set_profile_override("small")
        hint = profiles.ram_hint(lab_facts(STANDARD_SIZES, free=11), NAMES)
        self.assertIn("larger than the 'small' profile", hint)
        self.assertIn("resize", hint)
        cl.set_profile_override("standard")
        hint = profiles.ram_hint({"freeMemGB": 11, "vms": []}, NAMES)
        self.assertIn("'small' profile would fit", hint)
        self.assertIn("--profile small", hint)

    def test_the_ram_hint_is_empty_when_nothing_helps(self):
        self.assertEqual(profiles.ram_hint({"freeMemGB": 3, "vms": []}, NAMES), "")


# ── the checks that use it ───────────────────────────────────────────────────

class PreflightTests(ProfileTestCase):
    def test_a_built_lab_is_counted_at_its_real_size_not_the_profiles(self):
        # small profile (needs 7 + 3), but the built VMs are still standard sized (10 GB): 13 GB free is not enough
        cl.set_profile_override("small")
        facts = lab_facts(STANDARD_SIZES, free=12.0)
        res = preflight.check_ram(facts, NAMES, cl.get_preflight_config()["ram_headroom_gb"])
        self.assertEqual(res.status, "FAIL")
        self.assertIn("10 GB", res.detail)
        self.assertIn("resize", res.detail)
        facts = lab_facts(SMALL_SIZES, free=12.0)
        self.assertEqual(preflight.check_ram(facts, NAMES, 3).status, "PASS")

    def test_without_memory_facts_the_config_is_used(self):
        cl.set_profile_override("small")
        facts = {"freeMemGB": 11.0, "vms": [{"Name": n, "State": "Off", "Owned": True} for n in NAMES]}
        self.assertEqual(preflight.check_ram(facts, NAMES, 3).status, "PASS")        # 7 + 3 <= 11
        self.assertEqual(preflight.check_ram(dict(facts, freeMemGB=9.9), NAMES, 3).status, "FAIL")

    def test_running_vms_still_are_not_counted_twice(self):
        cl.set_profile_override("small")
        facts = lab_facts(SMALL_SIZES, free=4.0, state="Running")
        self.assertEqual(preflight.check_ram(facts, NAMES, 3).status, "PASS")

    def test_the_failed_check_suggests_a_profile_that_fits(self):
        res = preflight.check_ram({"freeMemGB": 11.0, "vms": []}, NAMES, 8)
        self.assertEqual(res.status, "FAIL")
        self.assertIn("'small' profile would fit", res.detail)

    def test_vm_sizes_warn_never_fail(self):
        cl.set_profile_override("small")
        res = preflight.check_vm_sizes(lab_facts(STANDARD_SIZES), NAMES)
        self.assertEqual([c.status for c in res], ["WARN"])
        self.assertIn("python main.py resize", res[0].detail)
        self.assertEqual(preflight.check_vm_sizes(lab_facts(SMALL_SIZES), NAMES), [])
        self.assertEqual(preflight.check_vm_sizes({"vms": []}, NAMES), [])
        # only the VMs being checked are reported: the workstation is 4 GB under both profiles, the domain controller is not
        self.assertEqual(preflight.check_vm_sizes(lab_facts(STANDARD_SIZES), [WS]), [])
        self.assertEqual(len(preflight.check_vm_sizes(lab_facts(STANDARD_SIZES), [DC])), 1)

    def test_preflight_runs_the_size_check(self):
        cl.set_profile_override("small")
        facts = dict(lab_facts(STANDARD_SIZES, free=60.0), vmms="Running", registered=[], ips=[], nats=[],
                     switches=[{"Name": "Default Switch", "Id": cl.get_uplink_switch_id(), "Type": "Internal", "Owned": False}])
        with m.patch.object(preflight, "check_media", return_value=[]), m.patch.object(preflight, "check_media_age", return_value=[]), \
                m.patch.object(preflight, "check_disk", return_value=preflight.Check("Free disk space", "PASS")), \
                m.patch.object(preflight, "check_golden", return_value=[]), m.patch.object(preflight, "check_config",
                                                                                         return_value=preflight.Check("Configuration", "PASS")):
            checks = preflight.run_checks(facts=facts, vm_names=NAMES)
        self.assertIn("VM memory matches the resource profile", [c.name for c in checks])

    def test_server_vms_below_their_minimum_fail_the_spec_check(self):
        cfg = cfg_with()
        cfg["resource_profiles"]["small"]["ram_gb"]["domain_controller"] = 1
        with m.patch.object(cl, "load_config", return_value=cfg):
            cl.set_profile_override("small")
            bad = [c for c in preflight.check_vm_specs() if c.status == "FAIL"]
        self.assertEqual(len(bad), 1)
        self.assertIn("2 GB RAM", bad[0].detail)

    def test_the_standard_specs_pass(self):
        self.assertTrue(all(c.status == "PASS" for c in preflight.check_vm_specs()))


# ── resize ───────────────────────────────────────────────────────────────────

class PlanResizeTests(ProfileTestCase):
    def rows(self):
        return profiles.lab_rows("small")

    def test_stopped_vms_that_differ_are_resized_in_lab_order(self):
        plan = profiles.plan_resize(lab_facts(STANDARD_SIZES), self.rows())
        self.assertEqual(plan["problems"], [])
        self.assertEqual(plan["changes"], [(ROUTER, 2, 1), (DC, 4, 2)])           # the workstation is already 4 GB

    def test_a_running_vm_that_needs_a_change_stops_the_whole_plan(self):
        facts = lab_facts(STANDARD_SIZES)
        facts["vms"][1]["State"] = "Running"
        plan = profiles.plan_resize(facts, self.rows())
        self.assertEqual(len(plan["problems"]), 1)
        self.assertIn(DC, plan["problems"][0])
        self.assertIn("Off", plan["problems"][0])

    def test_a_running_vm_that_is_already_right_is_not_a_problem(self):
        facts = lab_facts(STANDARD_SIZES)
        facts["vms"][2]["State"] = "Running"                                       # the workstation: 4 GB either way
        self.assertEqual(profiles.plan_resize(facts, self.rows())["problems"], [])

    def test_a_vm_that_is_not_ours_or_does_not_exist_is_a_problem(self):
        facts = lab_facts(STANDARD_SIZES)
        facts["vms"][0]["Owned"] = False
        del facts["vms"][1]
        problems = profiles.plan_resize(facts, self.rows())["problems"]
        self.assertTrue(any("not owned by this lab" in p and ROUTER in p for p in problems), problems)
        self.assertTrue(any("does not exist" in p and DC in p for p in problems), problems)

    def test_an_uncapped_vm_of_the_right_size_still_gets_its_cap(self):
        facts = lab_facts({ROUTER: 1, DC: 2, WS: 4}, cap=1048576)
        self.assertEqual(len(profiles.plan_resize(facts, self.rows())["changes"]), 3)

    def test_nothing_to_do_when_the_lab_already_matches(self):
        self.assertEqual(profiles.plan_resize(lab_facts(SMALL_SIZES), self.rows()), {"changes": [], "problems": []})


class ResizeLabTests(ProfileTestCase):
    def setUp(self):
        super().setUp()
        cl.set_profile_override("small")
        self.out = io.StringIO()
        self.run_ps = m.patch("core.profiles.run_ps").start()
        self.allowed = m.patch.object(ownership, "assert_vm_allowed").start()
        self.addCleanup(m.patch.stopall)

    def go(self, facts, **kw):
        kw.setdefault("sets", {})
        with contextlib.redirect_stdout(self.out):
            return profiles.resize_lab(facts=facts, **kw)

    def test_it_sets_each_changed_vm_to_the_profiles_size_and_nothing_else(self):
        self.assertEqual(self.go(lab_facts(STANDARD_SIZES)), 0)
        scripts = [c.args[0] for c in self.run_ps.call_args_list]
        self.assertEqual(len(scripts), 2)
        self.assertIn(f"'{ROUTER}'", scripts[0])
        self.assertIn("-StartupBytes 1024MB -MaximumBytes 1024MB", scripts[0])
        self.assertIn(f"'{DC}'", scripts[1])
        self.assertIn("-StartupBytes 2048MB -MaximumBytes 2048MB", scripts[1])
        for s in scripts:
            self.assertNotRegex(s, r"Remove-|Stop-VM|Start-VM|Set-VMProcessor|VHD")
        self.assertEqual([c.args[0] for c in self.allowed.call_args_list], [ROUTER, DC])

    def test_a_dry_run_changes_nothing(self):
        self.assertEqual(self.go(lab_facts(STANDARD_SIZES), dry_run=True), 0)
        self.run_ps.assert_not_called()
        self.assertIn(f"{DC}: 4 GB -> 2 GB", self.out.getvalue())

    def test_a_problem_changes_nothing_at_all(self):
        facts = lab_facts(STANDARD_SIZES)
        facts["vms"][1]["State"] = "Running"
        self.assertEqual(self.go(facts), 1)
        self.run_ps.assert_not_called()
        self.assertIn("Nothing was changed", self.out.getvalue())

    def test_a_lab_that_already_matches_is_left_alone(self):
        self.assertEqual(self.go(lab_facts(SMALL_SIZES)), 0)
        self.run_ps.assert_not_called()
        self.assertIn("already has the memory", self.out.getvalue())

    def test_a_vm_outside_the_allowlist_is_refused_before_anything_runs(self):
        from core.ownership import OwnershipError
        self.allowed.side_effect = OwnershipError("not ours")
        with self.assertRaises(OwnershipError):
            self.go(lab_facts(STANDARD_SIZES))
        self.run_ps.assert_not_called()

    def test_snapshots_are_mentioned_because_they_remember_the_old_size(self):
        self.go(lab_facts(STANDARD_SIZES), sets={"baseline": {"vms": {}, "complete": True, "created": "x"}})
        self.assertIn("baseline", self.out.getvalue())
        self.assertIn("OLD memory sizes", self.out.getvalue())

    def test_the_resize_script_has_the_same_memory_shape_as_a_new_vm(self):
        resize = ps_scripts.render("host/resize_vm_memory", vm_name="'X'", ram="2048MB")
        create = ps_scripts.load("host/create_vm")
        shape = lambda text: re.search(r"Set-VMMemory.*", text).group(0).replace("__RAM__", "2048MB")        # noqa: E731
        self.assertEqual(shape(resize).replace("-VMName $vm.Name", ""), shape(create).replace("-VMName $vmName", ""))
        self.assertIn("State -ne 'Off'", resize)


# ── the config check ─────────────────────────────────────────────────────────

class ConfigCheckTests(unittest.TestCase):
    def issues(self, mutate):
        cfg = cfg_with()
        mutate(cfg)
        return config_check.validate(cfg)

    def errors(self, mutate):
        return [f"{i.where}: {i.message}" for i in self.issues(mutate) if i.level == "ERROR"]

    def test_the_known_profiles_are_clean(self):
        self.assertEqual(config_check.validate(cfg_with()), [])

    def test_a_profile_below_the_os_minimum_is_an_error(self):
        e = self.errors(lambda c: c["resource_profiles"]["small"]["ram_gb"].update(workstation=3))
        self.assertTrue(any("resource_profiles.small.ram_gb.workstation" in x and "Windows 11" in x for x in e), e)
        e = self.errors(lambda c: c["resource_profiles"]["small"]["ram_gb"].update(domain_controller=1))
        self.assertTrue(any("domain_controller" in x and "2 GB" in x for x in e), e)

    def test_a_router_may_go_down_to_one_gb_but_not_below(self):
        self.assertEqual(self.errors(lambda c: c["resource_profiles"]["small"]["ram_gb"].update(router=1)), [])
        self.assertTrue(self.errors(lambda c: c["resource_profiles"]["small"]["ram_gb"].update(router=0)))

    def test_the_configured_vms_have_minimums_too(self):
        def shrink(c):
            next(v for v in c["virtual_machines"] if v["role"] == "domain_controller")["ram_gb"] = 1
        self.assertTrue(any("2 GB RAM" in x for x in self.errors(shrink)))

    def test_bad_shapes_are_errors(self):
        for label, mutate in {
            "unknown role": lambda c: c["resource_profiles"]["small"]["ram_gb"].update(printer=2),
            "not a number": lambda c: c["resource_profiles"]["small"]["ram_gb"].update(router="1"),
            "a decimal": lambda c: c["resource_profiles"]["small"]["ram_gb"].update(router=1.5),
            "ram_gb not an object": lambda c: c["resource_profiles"]["small"].update(ram_gb=[1, 2]),
            "negative reserve": lambda c: c["resource_profiles"]["small"].update(ram_headroom_gb=-1),
            "text reserve": lambda c: c["resource_profiles"]["small"].update(ram_headroom_gb="3"),
            "profile not an object": lambda c: c["resource_profiles"].update(small="small"),
            "profiles not an object": lambda c: c.update(resource_profiles=["small"]),
            "unknown active profile": lambda c: c.update(resource_profile="huge"),
        }.items():
            self.assertTrue(self.errors(mutate), label)

    def test_a_tiny_reserve_is_a_warning(self):
        issues = self.issues(lambda c: c["resource_profiles"]["small"].update(ram_headroom_gb=1))
        self.assertEqual([i.level for i in issues], ["WARN"])
        self.assertIn("paging", issues[0].message)

    def test_sizing_a_role_no_vm_has_is_a_warning(self):
        issues = self.issues(lambda c: c["virtual_machines"].__delitem__(
            next(i for i, v in enumerate(c["virtual_machines"]) if v["role"] == "storage")))
        self.assertEqual([(i.level, "storage" in i.where) for i in issues], [("WARN", True)])

    def test_no_profiles_at_all_is_fine(self):
        def drop(c):
            del c["resource_profiles"], c["resource_profile"]
        self.assertEqual(self.issues(drop), [])


# ── the command line and verify ──────────────────────────────────────────────

class CommandLineTests(ProfileTestCase):
    def run_cmd(self, *argv):
        import main
        seen = {}

        def probe(opts):
            seen["profile"] = cl.get_resource_profile_name()
            seen["ram"] = {v["role"]: v["ram_gb"] for v in cl.get_vms()}
            return 0
        out = io.StringIO()
        with m.patch.dict(main.DISPATCH, {"profiles": probe}), contextlib.redirect_stdout(out):
            rc = main.run_command(main.build_parser().parse_args(["profiles", *argv]))
        return rc, seen, out.getvalue()

    def test_the_commands_exist(self):
        import main
        self.assertIn("profiles", main.DISPATCH)
        self.assertIn("resize", main.DISPATCH)
        self.assertEqual(main.build_parser().parse_args(["resize", "--profile", "small", "--dry-run"]).profile, "small")

    def test_the_flag_selects_the_profile_for_that_command_only(self):
        rc, seen, _ = self.run_cmd("--profile", "small")
        self.assertEqual((rc, seen["profile"], seen["ram"]["domain_controller"]), (0, "small", 2))
        rc, seen, _ = self.run_cmd()                            # the next command (interactive mode) is back to the config's
        self.assertEqual((rc, seen["profile"], seen["ram"]["domain_controller"]), (0, "standard", 4))

    def test_a_wrong_profile_name_is_explained_not_a_traceback(self):
        rc, seen, text = self.run_cmd("--profile", "huge")
        self.assertEqual(rc, 1)
        self.assertEqual(seen, {}, "the command must not run")
        self.assertIn("unknown resource profile 'huge'", text)
        self.assertNotIn("Traceback", text)

    def test_resize_and_profiles_call_the_profile_module(self):
        import main
        with m.patch("core.profiles.resize_lab", return_value=0) as resize, contextlib.redirect_stdout(io.StringIO()):
            main.run_command(main.build_parser().parse_args(["resize", "--dry-run"]))
        resize.assert_called_once_with(dry_run=True)
        with m.patch("core.profiles.show_profiles", return_value=0) as show, contextlib.redirect_stdout(io.StringIO()):
            main.run_command(main.build_parser().parse_args(["profiles"]))
        show.assert_called_once_with()


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(cl.set_profile_override, None)

    def rows(self, cap_mb=None):
        """The host probe's output for a lab built exactly as the ACTIVE profile asks (every VM Dynamic Memory, startup = cap)."""
        exp = verify.Expectations.from_config()
        out = []
        for want in exp.vms:
            mb = want["ram_gb"] * 1024
            out.append(f"vm|{want['name']}|Off|2|{want['cpu']}|True|{mb}|{cap_mb or mb}")
        return exp, "\n".join(out) + "\n"

    def test_a_lab_sized_for_another_profile_is_told_to_resize(self):
        cl.set_profile_override("small")
        exp, text = self.rows()                          # hardware as the small profile wants it...
        text = text.replace("|1024|1024", "|2048|2048")  # ...except the router, still standard sized
        results = verify.eval_host(text, exp)
        failed = [r for r in results if r.status == "FAIL" and "hardware" in r.name]
        self.assertTrue(failed)
        self.assertIn("python main.py resize", failed[0].detail)

    def test_a_vm_with_the_wrong_cpu_count_is_not_told_to_resize(self):
        exp, text = self.rows()
        first = exp.vms[0]
        text = text.replace(f"|2|{first['cpu']}|True|", f"|2|{first['cpu'] + 5}|True|", 1)
        failed = [r for r in verify.eval_host(text, exp) if r.status == "FAIL" and "hardware" in r.name]
        self.assertTrue(failed)
        self.assertNotIn("resize", failed[0].detail)

    def test_the_expectations_follow_the_active_profile(self):
        standard = {v["role"]: v["ram_gb"] for v in verify.Expectations.from_config().vms}
        cl.set_profile_override("small")
        small = {v["role"]: v["ram_gb"] for v in verify.Expectations.from_config().vms}
        self.assertLess(small["domain_controller"], standard["domain_controller"])

    def test_an_uncapped_vm_is_pointed_at_resize(self):
        exp, text = self.rows(cap_mb=1048576)
        warned = [r for r in verify.eval_host(text, exp) if r.status == "WARN"]
        self.assertTrue(warned)
        self.assertIn("resize", warned[0].detail)


if __name__ == "__main__":
    unittest.main()
