"""
Offline tests of core/config_check.py: the shipped config must be clean, and every rule must catch
its own kind of mistake (one mutation per rule), so a student's typo is named before a build starts.
"""
import contextlib
import copy
import io
import unittest
import unittest.mock as m

import config_loader as cl
from core import config_check as cc
from core import preflight


def shipped():
    return copy.deepcopy(cl.load_config())


def vm(cfg, role):
    return next(v for v in cfg["virtual_machines"] if v["role"] == role)


def messages(cfg, level="ERROR"):
    return [f"{i.where}: {i.message}" for i in cc.validate(cfg) if i.level == level]


class ShippedConfigTests(unittest.TestCase):
    def test_the_shipped_config_has_no_errors_and_no_warnings(self):
        issues = cc.validate(shipped())
        self.assertEqual([f"{i.level} {i.where}: {i.message}" for i in issues], [])

    def test_validation_is_pure(self):
        cfg = shipped()
        before = copy.deepcopy(cfg)
        cc.validate(cfg)
        self.assertEqual(cfg, before)

    def test_an_empty_config_names_every_missing_section(self):
        text = "\n".join(messages({}))
        for section in ("environment", "hyperv", "virtual_machines", "active_directory", "dhcp"):
            self.assertIn(f"'{section}' section is missing", text)


class MutationTests(unittest.TestCase):
    """Each case breaks ONE thing; the validator must report it and say what it is."""

    def expect(self, mutate, needle, level="ERROR"):
        cfg = shipped()
        mutate(cfg)
        found = messages(cfg, level)
        self.assertTrue(any(needle in f for f in found), f"expected {level} containing {needle!r}, got {found}")

    # ── identity ─────────────────────────────────────────────────────────────
    def test_bad_lab_id(self):
        self.expect(lambda c: c["hyperv"].update(lab_id="Acme Lab"), "lab_id")
        self.expect(lambda c: c["hyperv"].update(lab_id="averyverylongid"), "lab_id")

    def test_lab_switch_must_not_be_the_uplink(self):
        self.expect(lambda c: c["hyperv"].update(internal_switch="Default Switch"), "must not be the uplink")

    def test_bad_domain_and_netbios_names(self):
        self.expect(lambda c: c["environment"].update(domain_name="notadomain"), "valid DNS name")
        self.expect(lambda c: c["environment"].update(netbios_name="THIS-NAME-IS-WAY-TOO-LONG"), "netbios_name")

    # ── network ──────────────────────────────────────────────────────────────
    def test_subnet_problems(self):
        self.expect(lambda c: c["environment"]["network"].update(subnet="not a network"), "not a network like")
        self.expect(lambda c: c["environment"]["network"].update(subnet="8.8.8.0/24"), "public range")
        self.expect(lambda c: c["environment"]["network"].update(subnet="192.168.4.0/31"), "between /16 and /29")

    def test_gateway_and_dns_must_match_the_router_and_the_dc(self):
        self.expect(lambda c: c["environment"]["network"].update(gateway="192.168.4.2"), "not the router's address")
        self.expect(lambda c: c["environment"]["network"].update(dns_primary="192.168.4.9"), "not the domain controller's address")

    def test_addresses_outside_the_subnet(self):
        self.expect(lambda c: c["environment"]["network"].update(gateway="10.0.0.1"), "outside the lab subnet")
        self.expect(lambda c: vm(c, "domain_controller").update(ip="192.168.9.3"), "outside the lab subnet")

    def test_network_and_broadcast_addresses_are_refused(self):
        self.expect(lambda c: vm(c, "domain_controller").update(ip="192.168.4.255"), "network/broadcast")

    def test_two_vms_cannot_share_an_ip(self):
        self.expect(lambda c: vm(c, "storage").update(ip="192.168.4.3"), "also used by")

    def test_a_vm_gateway_must_match(self):
        self.expect(lambda c: vm(c, "domain_controller").update(gateway="192.168.4.77"), "differs from the lab gateway")

    # ── virtual machines ─────────────────────────────────────────────────────
    def test_missing_roles(self):
        for role in ("router", "domain_controller", "workstation"):
            self.expect(lambda c, r=role: c["virtual_machines"].remove(vm(c, r)), f"no VM has the role '{role}'")

    def test_only_one_router_and_one_dc(self):
        def dup(c):
            extra = copy.deepcopy(vm(c, "router"))
            extra.update(name="AcmeRtr02", ip="192.168.4.2")
            c["virtual_machines"].append(extra)
        self.expect(dup, "more than one 'router'")

    def test_duplicate_and_invalid_names(self):
        self.expect(lambda c: vm(c, "storage").update(name="AcmePDC01"), "used twice")
        self.expect(lambda c: vm(c, "storage").update(name="Acme PDC 02"), "computer name")
        self.expect(lambda c: vm(c, "storage").update(name="ThisNameIsLongerThanFifteen"), "computer name")

    def test_unknown_role_and_generation(self):
        self.expect(lambda c: vm(c, "storage").update(role="toaster"), "not one of")
        self.expect(lambda c: vm(c, "storage").update(generation=1), "generation 2")

    def test_sizes_must_be_whole_numbers(self):
        self.expect(lambda c: vm(c, "router").update(ram_gb="two"), "ram_gb")
        self.expect(lambda c: vm(c, "router").update(cpu=0), "cpu")
        self.expect(lambda c: vm(c, "router").update(disk_gb=5), "disk_gb")
        self.expect(lambda c: vm(c, "domain_controller").update(additional_disks_gb=[60, "big"]), "additional_disks_gb[1]")

    def test_windows_11_minimums(self):
        self.expect(lambda c: vm(c, "workstation").update(ram_gb=2), "Windows 11 needs")
        self.expect(lambda c: vm(c, "workstation").update(cpu=1), "Windows 11 needs")

    def test_a_vm_must_sit_on_the_lab_switch(self):
        self.expect(lambda c: vm(c, "workstation").update(network="SomeOtherSwitch"), "not the lab switch")

    # ── DHCP ─────────────────────────────────────────────────────────────────
    def test_dhcp_range_order_and_bounds(self):
        self.expect(lambda c: c["dhcp"].update(start_ip="192.168.4.200", end_ip="192.168.4.150"), "must be below")
        self.expect(lambda c: c["dhcp"].update(end_ip="192.168.5.20"), "outside the lab subnet")

    def test_bad_exclusions(self):
        self.expect(lambda c: c["dhcp"].update(exclusions=["192.168.4.50-192.168.4.10"]), "must look like")
        self.expect(lambda c: c["dhcp"].update(exclusions=["nonsense"]), "must look like")
        self.expect(lambda c: c["dhcp"].update(exclusions=["192.168.4.1-192.168.9.9"]), "outside the lab subnet")

    def test_dhcp_must_agree_with_the_network(self):
        self.expect(lambda c: c["dhcp"].update(router="192.168.4.9"), "differs from the lab gateway")
        self.expect(lambda c: c["dhcp"].update(dns_server="192.168.4.9"), "differs from the DNS server")
        self.expect(lambda c: c["dhcp"].update(dns_domain="other.example"), "differs from the domain")
        self.expect(lambda c: c["dhcp"].update(subnet_mask="255.255.0.0"), "does not match")
        self.expect(lambda c: c["dhcp"].update(subnet_mask="banana"), "not a subnet mask")

    def test_the_workstation_reservation_must_be_inside_the_scope(self):
        self.expect(lambda c: vm(c, "workstation").update(ip="192.168.4.20"), "reservation")

    def test_a_server_inside_the_range_needs_an_exclusion(self):
        def inside(c):
            vm(c, "storage").update(ip="192.168.4.150")
        self.expect(inside, "no exclusion covers it", level="WARN")

    def test_an_exclusion_that_covers_the_server_clears_the_warning(self):
        cfg = shipped()
        vm(cfg, "storage").update(ip="192.168.4.150")
        cfg["dhcp"]["exclusions"].append("192.168.4.150-192.168.4.150")
        self.assertEqual(messages(cfg, "WARN"), [])

    # ── Active Directory ─────────────────────────────────────────────────────
    def test_a_child_ou_listed_before_its_parent(self):
        self.expect(lambda c: c["active_directory"].update(organizational_units=["CorporateOffice/IT", "CorporateOffice"]),
                    "needs its parent")

    def test_ou_names_and_duplicates(self):
        self.expect(lambda c: c["active_directory"]["organizational_units"].append("Bad,Name"), "illegal name part")
        self.expect(lambda c: c["active_directory"]["organizational_units"].append("CorporateOffice/IT"), "listed twice")

    def test_users(self):
        self.expect(lambda c: c["active_directory"]["users"][0].update(ou="Nowhere/Land"), "not in organizational_units")
        self.expect(lambda c: c["active_directory"]["users"][1].update(username="SecTest"), "used twice")
        self.expect(lambda c: c["active_directory"]["users"][0].update(username="a" * 25), "username")
        self.expect(lambda c: c["active_directory"]["users"][0].update(username="bad/name"), "username")

    def test_a_short_literal_password_is_a_warning(self):
        self.expect(lambda c: c["active_directory"]["users"][0].update(password="abc"), "shorter than 8", level="WARN")

    # ── shares, home folders, join ───────────────────────────────────────────
    def test_shares(self):
        self.expect(lambda c: c["shared_folders"][1].update(name="Users$"), "not used by another share")
        self.expect(lambda c: c["shared_folders"][0].update(path="Users"), "drive path")

    def test_home_directories(self):
        self.expect(lambda c: c["home_directories"][0].update(user="Nobody"), "not in active_directory.users")
        self.expect(lambda c: c["home_directories"][0].update(path="\\\\OtherServer\\Users$\\SecTest"), "not on the domain controller")

    def test_domain_join(self):
        self.expect(lambda c: c["domain_join"].update(workstations=["AcmeWks9999"]), "not a workstation defined")
        self.expect(lambda c: c["domain_join"].update(target_ou="Missing/OU"), "not in organizational_units")

    # ── misc ─────────────────────────────────────────────────────────────────
    def test_golden_flag_must_be_a_boolean(self):
        self.expect(lambda c: c.update(golden_images={"enabled": "yes"}), "true or false")

    def test_golden_images_must_be_a_list_of_known_images(self):
        self.expect(lambda c: c.update(golden_images={"enabled": True, "images": "server-core"}), "list of image names")
        self.expect(lambda c: c.update(golden_images={"enabled": True, "images": [3]}), "list of image names")
        self.expect(lambda c: c.update(golden_images={"enabled": True, "images": ["server-core", "windows-11"]}),
                    "'windows-11' is not a golden image")

    def test_a_valid_image_list_is_accepted(self):
        cfg = shipped()
        cfg["golden_images"] = {"enabled": True, "images": ["server-core", "server-desktop"]}
        self.assertEqual(messages(cfg) + messages(cfg, "WARN"), [])

    def test_listing_no_image_while_golden_images_are_on_is_pointless(self):
        self.expect(lambda c: c.update(golden_images={"enabled": True, "images": []}), "set enabled to false", level="WARN")

    def test_iso_names_get_a_warning(self):
        self.expect(lambda c: c["install_media"].update(windows_iso="install_media/win11.zip"), "does not end in .iso", level="WARN")

    def test_every_issue_says_where(self):
        cfg = shipped()
        vm(cfg, "router").update(ram_gb="x")
        cfg["dhcp"]["router"] = "192.168.4.9"
        for i in cc.validate(cfg):
            self.assertTrue(i.where and i.message)


class ReportTests(unittest.TestCase):
    def test_print_report_returns_false_only_on_errors(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cc.print_report([]))
            self.assertTrue(cc.print_report([cc.Issue("WARN", "x", "y")]))
            self.assertFalse(cc.print_report([cc.Issue("ERROR", "x", "y")]))

    def test_errors_sort_before_warnings(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cc.print_report([cc.Issue("WARN", "a", "warned"), cc.Issue("ERROR", "z", "failed")])
        text = out.getvalue()
        self.assertLess(text.index("failed"), text.index("warned"))


class PreflightIntegrationTests(unittest.TestCase):
    def test_a_clean_config_passes(self):
        self.assertEqual(preflight.check_config().status, "PASS")

    def test_an_error_fails_the_build_and_points_at_validate_when_there_are_many(self):
        bad = shipped()
        for role in ("router", "domain_controller", "workstation"):
            bad["virtual_machines"].remove(vm(bad, role))
        with m.patch.object(cl, "load_config", return_value=bad):
            c = preflight.check_config()
        self.assertEqual(c.status, "FAIL")
        self.assertIn("python main.py validate", c.detail)

    def test_warnings_do_not_fail(self):
        warn_only = shipped()
        warn_only["install_media"]["windows_iso"] = "install_media/win11.zip"
        with m.patch.object(cl, "load_config", return_value=warn_only):
            self.assertEqual(preflight.check_config().status, "WARN")

    def test_preflight_runs_it_first(self):
        facts = {"vms": [], "registered": [], "switches": [], "ips": [], "nats": [], "vmms": "Running", "freeMemGB": 64}
        names = [c.name for c in preflight.run_checks(facts=facts)]
        self.assertEqual(names[0], "Configuration")


class FriendlyFailureTests(unittest.TestCase):
    """A failed command explains itself in plain lines; only real bugs show a traceback."""

    def run_failing(self, error, command="build"):
        import main
        opts = main.build_parser().parse_args([command])
        out = io.StringIO()
        with m.patch.dict(main.DISPATCH, {command: m.Mock(side_effect=error)}), contextlib.redirect_stdout(out):
            rc = main.run_command(opts)
        return rc, out.getvalue()

    def test_a_preflight_failure_is_a_message_not_a_traceback(self):
        from core.preflight import PreflightError
        rc, out = self.run_failing(PreflightError("Preflight failed; nothing was changed. Fix the FAIL items above and retry."))
        self.assertEqual(rc, 1)
        self.assertIn("! Preflight failed", out)
        self.assertNotIn("Traceback", out)
        self.assertIn("run again", out)                       # a build can be resumed
        self.assertIn("logs/deployment.log", out)

    def test_the_powershell_source_is_not_dumped_on_the_user(self):
        err = RuntimeError("PowerShell failed (exit 1).\nCMD: New-VM -Name secret-looking-thing ...\nERR: The VM name is invalid.")
        rc, out = self.run_failing(err, "golden")
        self.assertEqual(rc, 1)
        self.assertIn("The VM name is invalid.", out)
        self.assertNotIn("New-VM", out)
        self.assertNotIn("run again", out, "the resume hint is for builds")

    def test_long_messages_are_cut(self):
        rc, out = self.run_failing(RuntimeError("\n".join(f"line {i}" for i in range(40))))
        self.assertIn("line 0", out)
        self.assertNotIn("line 39", out)
        self.assertIn("...", out)

    def test_a_timeout_a_missing_file_and_a_bad_value_are_expected_failures(self):
        for e in (TimeoutError("did not come back"), FileNotFoundError("ISO not found: x.iso"), ValueError("bad config")):
            rc, out = self.run_failing(e)
            self.assertEqual(rc, 1, e)
            self.assertIn(str(e), out)

    def test_a_real_bug_is_not_hidden(self):
        with self.assertRaises(ZeroDivisionError):
            self.run_failing(ZeroDivisionError("bug"))

    def test_lifecycle_errors_and_success_codes_still_work(self):
        from core import lifecycle
        rc, out = self.run_failing(lifecycle.LifecycleError("give the snapshot a name"), "snapshot")
        self.assertEqual(rc, 1)
        self.assertIn("give the snapshot a name", out)
        import main
        with m.patch.dict(main.DISPATCH, {"validate": m.Mock(return_value=None)}):
            self.assertEqual(main.run_command(main.build_parser().parse_args(["validate"])), 0)
        with m.patch.dict(main.DISPATCH, {"validate": m.Mock(return_value=3)}):
            self.assertEqual(main.run_command(main.build_parser().parse_args(["validate"])), 3)


class CliTests(unittest.TestCase):
    def test_validate_exit_codes(self):
        import main
        opts = main.build_parser().parse_args(["validate"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main.cmd_validate(opts), 0)
            bad = shipped()
            bad["dhcp"]["router"] = "192.168.4.99"
            with m.patch.object(cl, "load_config", return_value=bad):
                self.assertEqual(main.cmd_validate(opts), 1)


if __name__ == "__main__":
    unittest.main()
