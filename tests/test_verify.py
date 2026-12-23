"""
Offline tests of core/verify.py: canned guest output in, results out.  No VMs.

The "good" output below mirrors what the probes printed on the real, fully built lab
(domain, policy, OUs, users, DNS, DHCP, shares, GPO, workstation, NAT path).  Each
mutation test then breaks exactly one thing and asserts that a check notices.
"""
import re
import unittest
import unittest.mock as m

from core import verify as v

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
              f"reservation|{EXP.reservation_ip}|00-15-5d-86-73-67|{EXP.ws_vm}", "dhcp_authorized=True"]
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


GOOD = {
    "router": (good_router, v.eval_router), "dc_core": (good_dc_core, v.eval_dc_core),
    "dc_directory": (good_directory, v.eval_dc_directory), "dc_services": (good_services, v.eval_dc_services),
    "workstation": (good_workstation, v.eval_workstation),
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
                   m.patch("core.hyperv_manager.license_state", license_state)]
        return patches, calls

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
