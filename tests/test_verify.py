"""
Offline tests of core/verify.py: canned guest output in, results out.  No VMs.

The "good" output below mirrors what the probes printed on the real, fully built lab
(domain, policy, OUs, users, DNS, DHCP, shares, GPO, workstation, NAT path).  Each
mutation test then breaks exactly one thing and asserts that a check notices.
"""
import re
import unittest
import unittest.mock as m

import config_loader as cl
from core import verify as v

# The security baseline ships OFF until a live build proves it, but these tests must keep exercising its checks,
# so the expectations are built with it switched on.  (The shipped, off state is tested in test_security_baseline.)
with m.patch.object(cl, "get_security_baseline_config", return_value={"enabled": True, "skip": []}):
    EXP = v.Expectations.from_config()


def good_router():
    return "\n".join([
        "remoteaccess=Running", "nat_uplink=True", "nat_lab=True",
        f"lab_ip={EXP.gateway}", "uplink_ip=172.20.133.136", "internet=True"])


def good_dc_core():
    p = EXP.policy
    lines = [f"svc_{s}=Running" for s in ("NTDS", "DNS", "DHCPServer", "ADWS", "Netlogon", "KDC")]
    lines += [f"domain={EXP.domain}", f"netbios={EXP.netbios}", "role=5", "complexity=True"]
    lines += [f"{k}={val}" for k, val in p.items()]
    return "\n".join(lines)


def good_directory():
    lines = [f"ou|{d}" for d in EXP.ou_dns] + [f"ou|OU=Domain Controllers,{EXP.domain_dn}"]
    for sam, enabled, ou in EXP.users:
        lines.append(f"user|{sam}|{enabled}|CN={sam} Display,{ou}")
    lines.append(f"computer|{EXP.ws_vm}|CN={EXP.ws_vm.upper()},{EXP.ws_ou_dn}")
    return "\n".join(lines)


def good_services():
    s = EXP.scope
    lines = [f"zone|{EXP.domain}|True", f"zone|{EXP.reverse_zone}|True"]
    lines += [f"rec|{h}|{ip}" for h, ip in EXP.dns_records.items()]
    lines += ["forwarders=1.1.1.1,8.8.8.8",
              f"scope|{s['name']}|{s['start']}|{s['end']}|Active",
              f"opt3={s['router']}", f"opt6={s['dns']}", f"opt15={s['dns_domain']}",
              f"reservation|{EXP.reservation_ip}|00-15-5d-86-73-67|{EXP.ws_vm}", "dhcp_authorized=True", "dhcp_servicing=True"]
    lines += [f"share|{n}|{p}|True" for n, p in EXP.shares]
    lines += [f"home|{p}|True" for p in EXP.home_paths]
    lines += ["data_volume=Fixed/NTFS", "gpo_exists=True", "gpo_linked=True"]
    lines += [f"gpoval|{k}|{val}" for k, val in EXP.gpo_values.items()]
    return "\n".join(lines)


def good_workstation():
    return "\n".join([
        f"domain={EXP.domain}", "joined=True", "secure_channel=True",
        f"ip={EXP.scope['start']}", f"gateway={EXP.gateway}", f"dns={EXP.dns_primary}", "dhcp=Enabled",
        "tcp443=True", f"first_hop={EXP.gateway}", "resolves=True", "gpo_applied=True"])


def good_dc_baseline():
    lines = []
    for gp in EXP.baseline["gpos"]:
        lines.append(f"bgpo|{gp['name']}|True|True")
        lines += [f"bval|{gp['name']}|{k}|{val}|{d}" for k, val, _t, d in gp["rows"]]
    return "\n".join(lines)


def audit_label(a):
    return " and ".join(n for n, on in (("Success", a.success), ("Failure", a.failure)) if on) or "No Auditing"


def good_rdp():
    return "\n".join(["rdp_allowed=True", "rdp_nla=True", "rdp_firewall=True", "rdp_service=Running", "rdp_listening=True"])


def good_effective(rows, audit):
    return "\n".join([f"beff|{k}|{val}|{d}" for k, val, _t, d in rows] + [f"baudit|{a.guid}|{audit_label(a)}" for a in audit])


GOOD = {
    "router": (good_router, v.eval_router), "dc_core": (good_dc_core, v.eval_dc_core),
    "dc_directory": (good_directory, v.eval_dc_directory), "dc_services": (good_services, v.eval_dc_services),
    "workstation": (good_workstation, v.eval_workstation),
    "rdp": (good_rdp, v.eval_dc_rdp),
    "dc_baseline": (good_dc_baseline, v.eval_dc_baseline),
    "dc_effective": (lambda: good_effective(EXP.baseline["dc_rows"], EXP.baseline["dc_audit"]), v.eval_dc_effective),
    "ws_effective": (lambda: good_effective(EXP.baseline["ws_rows"], EXP.baseline["ws_audit"]), v.eval_ws_effective),
}


def failures(text, evaluator):
    return [r for r in evaluator(text, EXP) if r.status == "FAIL"]


class ParsingTests(unittest.TestCase):
    def test_kv_and_rows_do_not_confuse_each_other(self):
        text = "domain=ad.acme.edu\nou|OU=Users,DC=ad,DC=acme,DC=edu\nrole=5\nnoise line"
        self.assertEqual(v.parse_kv(text), {"domain": "ad.acme.edu", "role": "5"})   # DN row not parsed as kv
        self.assertEqual(v.parse_rows(text, "ou"), [["OU=Users,DC=ad,DC=acme,DC=edu"]])

    def test_empty_and_none(self):
        self.assertEqual(v.parse_kv(None), {})
        self.assertEqual(v.parse_rows("", "ou"), [])


class GoodLabPassesTests(unittest.TestCase):
    def test_every_area_passes_on_good_output(self):
        for name, (make, evaluator) in GOOD.items():
            results = evaluator(make(), EXP)
            self.assertTrue(results, name)
            self.assertEqual([r for r in results if r.status != "PASS"], [], name)

    def test_expectations_are_derived_from_the_config(self):
        self.assertEqual(EXP.domain, "ad.acme.edu")
        self.assertEqual(EXP.reverse_zone, "4.168.192.in-addr.arpa")
        self.assertIn("OU=SecTest,OU=Users,OU=CorporateOffice,DC=ad,DC=acme,DC=edu", EXP.ou_dns)
        self.assertEqual(EXP.ws_ou_dn, "OU=Computers,OU=CorporateOffice,DC=ad,DC=acme,DC=edu")
        self.assertIn(("CorpUser", False, "OU=Users,OU=CorporateOffice,DC=ad,DC=acme,DC=edu"), EXP.users)


class DriftIsCaughtTests(unittest.TestCase):
    def assertCaught(self, area, mutate, expect_text):
        make, evaluator = GOOD[area]
        bad = mutate(make())
        self.assertNotEqual(bad, make(), "mutation did not change anything")
        names = " | ".join(f"{r.name}: {r.detail}" for r in failures(bad, evaluator))
        self.assertIn(expect_text.lower(), names.lower(), names or "nothing failed")

    # router
    def test_remoteaccess_stopped(self):
        self.assertCaught("router", lambda t: t.replace("remoteaccess=Running", "remoteaccess=Stopped"), "Remote Access")

    def test_no_uplink_lease(self):
        self.assertCaught("router", lambda t: t.replace("172.20.133.136", "169.254.18.42"), "lease")

    def test_router_has_no_internet(self):
        self.assertCaught("router", lambda t: t.replace("internet=True", "internet=False"), "internet")

    def test_nat_missing(self):
        self.assertCaught("router", lambda t: t.replace("nat_lab=True", "nat_lab=False"), "NAT")

    # domain controller
    def test_service_down(self):
        self.assertCaught("dc_core", lambda t: t.replace("svc_DHCPServer=Running", "svc_DHCPServer=Stopped"), "DHCPServer")

    def test_not_promoted(self):
        self.assertCaught("dc_core", lambda t: t.replace("role=5", "role=3"), "domain controller")

    def test_wrong_domain(self):
        self.assertCaught("dc_core", lambda t: t.replace("domain=ad.acme.edu", "domain=other.local"), "Domain name")

    def test_weak_password_policy(self):
        self.assertCaught("dc_core", lambda t: t.replace("minlen=10", "minlen=7"), "minlen=7")

    # directory
    def test_missing_ou(self):
        self.assertCaught("dc_directory",
                          lambda t: "\n".join(l for l in t.splitlines() if not l.startswith("ou|OU=IT,")), "OU=IT")

    def test_user_missing(self):
        self.assertCaught("dc_directory", lambda t: re.sub(r"user\|SecTest\|.*", "user|SecTest|MISSING|", t), "SecTest")

    def test_user_in_wrong_ou(self):
        self.assertCaught("dc_directory",
                          lambda t: re.sub(r"(user\|SecTest\|True\|CN=[^,]+),.*", r"\1,CN=Users,DC=ad,DC=acme,DC=edu", t),
                          "expected under")

    def test_disabled_user_that_should_be_enabled(self):
        self.assertCaught("dc_directory", lambda t: t.replace("user|SecTest|True", "user|SecTest|False"), "enabled")

    def test_workstation_not_in_target_ou(self):
        self.assertCaught("dc_directory",
                          lambda t: re.sub(r"computer\|.*", f"computer|{EXP.ws_vm}|CN={EXP.ws_vm},CN=Computers,{EXP.domain_dn}", t),
                          "Computer account")

    # dns / dhcp / shares / gpo
    def test_missing_dns_record(self):
        self.assertCaught("dc_services", lambda t: re.sub(rf"rec\|{EXP.dc_vm}\|.*", f"rec|{EXP.dc_vm}|", t), "A record")

    def test_dhcp_not_authorized(self):
        self.assertCaught("dc_services", lambda t: t.replace("dhcp_authorized=True", "dhcp_authorized=False"), "authorized")

    def test_dhcp_scope_inactive(self):
        self.assertCaught("dc_services", lambda t: t.replace("|Active", "|Inactive"), "Scope")

    def test_dhcp_router_option_wrong(self):
        self.assertCaught("dc_services", lambda t: t.replace("opt3=192.168.4.1", "opt3=10.0.0.1"), "router")

    def test_no_reservation(self):
        self.assertCaught("dc_services", lambda t: re.sub(r"reservation\|.*\n?", "", t), "Reservation")

    def test_share_missing(self):
        self.assertCaught("dc_services", lambda t: "\n".join(l for l in t.splitlines() if not l.startswith("share|PUB|")), "PUB")

    def test_data_volume_not_ntfs(self):
        self.assertCaught("dc_services", lambda t: t.replace("Fixed/NTFS", "CD-ROM/"), "Data volume")

    def test_gpo_unlinked(self):
        self.assertCaught("dc_services", lambda t: t.replace("gpo_linked=True", "gpo_linked=False"), "linked")

    def test_gpo_setting_drifted(self):
        self.assertCaught("dc_services", lambda t: t.replace("InactivityTimeoutSecs|600", "InactivityTimeoutSecs|0"), "InactivityTimeoutSecs")

    # workstation
    def test_not_joined(self):
        self.assertCaught("workstation", lambda t: t.replace("joined=True", "joined=False"), "Joined")

    def test_broken_secure_channel(self):
        self.assertCaught("workstation", lambda t: t.replace("secure_channel=True", "secure_channel=False"), "Secure channel")

    def test_static_or_out_of_scope_address(self):
        self.assertCaught("workstation", lambda t: t.replace("ip=192.168.4.100", "ip=169.254.4.4"), "DHCP scope")

    def test_traffic_not_going_through_the_router(self):
        self.assertCaught("workstation", lambda t: t.replace(f"first_hop={EXP.gateway}", "first_hop=10.9.9.9"), "THROUGH the router")

    def test_gpo_not_applied(self):
        self.assertCaught("workstation", lambda t: t.replace("gpo_applied=True", "gpo_applied=False"), "applied")


LAB_SWITCH_ID = "11111111-2222-3333-4444-555555555555"


def good_host(state="Running"):
    """What the host probe prints for a correctly built lab (per EXP): hardware, NICs, no media."""
    rows = []
    for want in EXP.vms:
        mb = want["ram_gb"] * 1024
        rows.append(f"vm|{want['name']}|{state}|2|{want['cpu']}|True|{mb}|{mb}")
        rows.append(f"nic|{want['name']}|Lab|{EXP.lab_switch}|{LAB_SWITCH_ID}|Private|True")
        if want["role"] == "router":
            rows.append(f"nic|{want['name']}|Uplink|Default Switch|{EXP.uplink_id}|Internal|True")
    return "\n".join(rows) + "\n"


def host_failures(text):
    return [r for r in v.eval_host(text, EXP) if r.status == "FAIL"]


class HostSideTests(unittest.TestCase):
    ROUTER = EXP.router_vm
    DC = EXP.dc_vm

    def test_a_correct_lab_passes_everything(self):
        results = v.eval_host(good_host(), EXP)
        self.assertEqual([r for r in results if r.status != "PASS"], [])
        self.assertEqual(len(results), 4 * len(EXP.vms))

    def test_a_vm_that_does_not_exist_is_left_to_the_vm_checks(self):
        self.assertEqual(v.eval_host("missing|" + self.DC + "\n", EXP), [])

    def test_a_nic_on_some_other_switch_is_a_failure(self):
        bad = good_host().replace(f"nic|{self.DC}|Lab|{EXP.lab_switch}|{LAB_SWITCH_ID}|Private|True",
                                  f"nic|{self.DC}|Lab|Home Network|99999999-0000-0000-0000-000000000000|External|True")
        found = host_failures(bad)
        self.assertTrue(any("not the lab switch" in r.detail and self.DC in r.name for r in found), found)

    def test_only_the_router_may_use_the_uplink(self):
        bad = good_host() + f"nic|{self.DC}|Uplink|Default Switch|{EXP.uplink_id}|Internal|True\n"
        found = host_failures(bad)
        self.assertTrue(any("only the router may be" in r.detail for r in found), found)

    def test_the_router_must_have_its_uplink(self):
        bad = "\n".join(ln for ln in good_host().splitlines() if "|Uplink|" not in ln) + "\n"
        found = host_failures(bad)
        self.assertTrue(any("0 NICs on the uplink (expected 1)" in r.detail for r in found), found)

    def test_the_lab_switch_must_be_private(self):
        bad = good_host().replace(f"{LAB_SWITCH_ID}|Private", f"{LAB_SWITCH_ID}|External", 1)
        self.assertTrue(any("not Private" in r.detail for r in host_failures(bad)))

    def test_a_disconnected_nic_is_a_failure(self):
        bad = good_host().replace("Private|True", "Private|False", 1)
        self.assertTrue(any("not connected" in r.detail for r in host_failures(bad)))

    def test_a_nic_with_no_switch_is_a_failure(self):
        bad = good_host() + f"nic|{self.DC}|Extra|none|none|none|False\n"
        self.assertTrue(host_failures(bad))

    def test_leftover_install_media_is_a_failure(self):
        bad = good_host() + f"dvd|{self.DC}|Windows_Server_Eval.iso\n"
        found = host_failures(bad)
        self.assertTrue(any("Windows_Server_Eval.iso" in r.detail and "Setup" in r.detail for r in found), found)

    def test_hardware_that_differs_from_the_config_fails(self):
        want = next(w for w in EXP.vms if w["role"] == "domain_controller")
        bad = good_host().replace(f"vm|{self.DC}|Running|2|{want['cpu']}|", f"vm|{self.DC}|Running|2|{want['cpu'] + 6}|")
        self.assertTrue(any("hardware" in r.name for r in host_failures(bad)))
        bad = good_host().replace(f"vm|{self.DC}|Running|2|", f"vm|{self.DC}|Running|1|")
        self.assertTrue(any("hardware" in r.name for r in host_failures(bad)))

    def test_an_uncapped_vm_is_a_warning_not_a_failure(self):
        want = next(w for w in EXP.vms if w["role"] == "domain_controller")
        mb = want["ram_gb"] * 1024
        bad = good_host().replace(f"|True|{mb}|{mb}", f"|True|{mb}|1048576", 1)
        results = v.eval_host(bad, EXP)
        self.assertEqual([r for r in results if r.status == "FAIL"], [])
        warned = [r for r in results if r.status == "WARN"]
        self.assertEqual(len(warned), 1)
        self.assertIn("1048576", warned[0].detail)

    def test_a_warning_does_not_fail_the_report(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = v.print_report([v.Result("g", "a", "PASS"), v.Result("g", "b", "WARN", "meh")])
        self.assertTrue(ok)
        self.assertIn("1 warning(s)", out.getvalue())

    def test_the_host_probe_is_rendered_and_read_only(self):
        text = v.render("host/verify_vms", vm_names=v.ps_array(["A", "B"]))
        self.assertIn("@('A','B')", text)
        self.assertIsNone(re.search(r"\b(Set|New|Add|Remove|Restart|Stop|Start|Enable|Disable|Rename|Move)-[A-Za-z]+", text))
        self.assertNotIn("Notes", text, "other labs' Notes must never be read")

    def test_a_host_probe_failure_is_a_failed_check_not_a_crash(self):
        with m.patch("utils.powershell_runner.run_ps", side_effect=RuntimeError("Hyper-V not available")):
            results = v._host_results(EXP)
        self.assertEqual([r.status for r in results], ["FAIL"])
        self.assertIn("could not run", results[0].detail)


class ProbeRenderingTests(unittest.TestCase):
    def test_no_unfilled_tokens_and_values_are_quoted(self):
        probes = v.build_probes(EXP)
        for name, script in probes.items():
            self.assertIsNone(re.search(r"__[A-Z_]+__", script), f"{name} still has a placeholder")
        self.assertIn("@('SecTest','CorpUser')", probes["dc_directory"])
        self.assertIn("'ACME Baseline Policy'", probes["dc_services"])

    def test_probes_are_read_only(self):
        # nothing that changes state may appear in a probe
        forbidden = re.compile(r"\b(Set|New|Add|Remove|Restart|Stop|Start|Install|Enable|Disable|Rename|Move)-[A-Za-z]+", re.I)
        for name, script in v.build_probes(EXP).items():
            self.assertIsNone(forbidden.search(script), f"{name} contains a state-changing cmdlet")


class RunnerTests(unittest.TestCase):
    def fake_layer(self, states, outputs=None, licenses=None):
        probes = v.build_probes(EXP)
        by_script = {probes[k]: GOOD[k][0]() for k in GOOD}
        if outputs:
            by_script.update(outputs)
        calls = []

        def exec_in_vm(vm, script, **kw):
            calls.append(vm)
            out = by_script[script]
            if isinstance(out, Exception):
                raise out
            return out

        def vm_record(name):
            st = states.get(name)
            return None if st is None else {"Name": name, "State": st[0], "Owned": st[1]}

        def license_state(name):
            return (licenses or {}).get(name, {"ok": True, "status": 1, "grace_minutes": 259200, "name": "Windows(R) Eval"})

        patches = [m.patch("core.hyperv_manager.exec_in_vm", exec_in_vm),
                   m.patch("core.hyperv_manager.vm_record", vm_record),
                   m.patch("core.hyperv_manager.license_state", license_state),
                   # the host-side probe must never reach a real Hyper-V from a test
                   m.patch("utils.powershell_runner.run_ps", lambda *a, **k: self.host_text)]
        return patches, calls

    host_text = None

    def setUp(self):
        self.host_text = good_host()

    def run_with(self, states, **kw):
        patches, calls = self.fake_layer(states, **kw)
        for p in patches:
            p.start()
        try:
            return v.run_verify(EXP), calls
        finally:
            for p in patches:
                p.stop()

    def running(self, **over):
        s = {EXP.router_vm: ("Running", True), EXP.dc_vm: ("Running", True), EXP.ws_vm: ("Running", True)}
        s.update(over)
        return s

    def test_healthy_lab_has_no_failures(self):
        results, _ = self.run_with(self.running())
        self.assertEqual([r for r in results if r.status != "PASS"], [])
        self.assertGreater(len(results), 30)

    def test_stopped_vm_is_reported_skipped_and_never_probed(self):
        results, calls = self.run_with(self.running(**{EXP.ws_vm: ("Off", True)}))
        self.assertNotIn(EXP.ws_vm, calls)
        self.assertTrue(any(r.status == "FAIL" and EXP.ws_vm in r.name for r in results))
        self.assertTrue(any(r.status == "SKIP" for r in results))

    def test_vm_that_is_not_ours_is_refused(self):
        results, calls = self.run_with(self.running(**{EXP.dc_vm: ("Running", False)}))
        self.assertNotIn(EXP.dc_vm, calls)
        self.assertTrue(any("not tagged" in r.detail for r in results))

    def test_missing_vm_fails(self):
        states = self.running()
        del states[EXP.router_vm]
        results, _ = self.run_with(states)
        self.assertTrue(any(r.status == "FAIL" and "no such VM" in r.detail for r in results))

    def test_probe_error_is_a_failure_not_a_crash(self):
        probes = v.build_probes(EXP)
        results, _ = self.run_with(self.running(), outputs={probes["workstation"]: RuntimeError("PSDirect timed out")})
        bad = [r for r in results if r.status == "FAIL"]
        self.assertEqual(len(bad), 1)
        self.assertIn("could not run", bad[0].detail)

    def test_expired_license_fails(self):
        results, _ = self.run_with(self.running(), licenses={EXP.ws_vm: {"ok": False, "status": 5, "grace_minutes": 0, "name": "EnterpriseEval"}})
        bad = [r for r in results if r.status == "FAIL"]
        self.assertEqual(len(bad), 1)
        self.assertIn("shuts the VM down", bad[0].detail)


if __name__ == "__main__":
    unittest.main()
