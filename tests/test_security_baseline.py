"""
Offline tests of the security baseline (infrastructure/security_baseline.py and the parts of verify,
config_check, main and the build that use it).  No Hyper-V, no VMs, no Active Directory: the planning is
pure, the scripts are rendered and inspected, and the guest layer is faked.
"""
import contextlib
import copy
import io
import re
import shutil
import subprocess
import unittest
import unittest.mock as m

import config_loader as cl
from core import config_check, verify as v
from infrastructure import security_baseline as sb
from tests import test_verify as tv

SHIPPED = copy.deepcopy(cl.load_config())
DC = cl.get_dc_name()
WS = cl.get_workstation_name()


def cfg_with(**section):
    cfg = copy.deepcopy(SHIPPED)
    cfg["security_baseline"] = {"enabled": True, "skip": [], **section}
    return cfg


class ConfigCase(unittest.TestCase):
    config = None

    def setUp(self):
        p = m.patch.object(cl, "load_config", return_value=self.config or cfg_with())
        p.start()
        self.addCleanup(p.stop)


def quiet(fn, *a, **k):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*a, **k)
    return result, out.getvalue()


# ── the catalog itself ───────────────────────────────────────────────────────

class CatalogTests(unittest.TestCase):
    def test_ids_are_unique_boring_and_documented(self):
        ids = [s.id for s in sb.CATALOG]
        self.assertEqual(len(ids), len(set(ids)))
        for s in sb.CATALOG:
            self.assertRegex(s.id, r"^[a-z0-9]+(-[a-z0-9]+)*$")
            self.assertTrue(s.title and s.why and s.group, s.id)
            self.assertIn(s.gpo, (sb.COMPUTERS, sb.DOMAIN_CONTROLLERS))
            self.assertTrue(s.items, s.id)
        self.assertNotIn(sb.AUDIT_ID, ids)

    def test_every_value_is_well_formed(self):
        for s in sb.CATALOG:
            for key, value, kind, data in s.items:
                self.assertTrue(key.startswith("HKLM\\"), (s.id, key))
                self.assertNotIn("|", key + value + str(data), "the scripts split rows on '|'")
                self.assertTrue(value, s.id)
                self.assertIn(kind, (sb.DWORD, sb.STRING))
                if kind == sb.DWORD:
                    self.assertIsInstance(data, int)
                    self.assertTrue(0 <= data <= 0xFFFFFFFF, (s.id, data))

    def test_no_two_settings_write_the_same_value(self):
        seen = {}
        for s in sb.CATALOG:
            for key, value, _t, _d in s.items:
                self.assertNotIn((key.lower(), value.lower()), seen, f"{s.id} and {seen.get((key.lower(), value.lower()))}")
                seen[(key.lower(), value.lower())] = s.id

    def test_nothing_in_it_can_lock_the_tool_out_of_its_own_lab(self):
        # The tool signs in as the built-in Administrator over PowerShell Direct and reaches AD over ADWS.
        never = {"filteradministratortoken", "localaccounttokenfilterpolicy", "enablelua", "fdenytsconnections",
                 "disableadmin", "restrictremotesam", "scenoapplylegacyauditpolicy_off", "dontdisplaylastusername"}
        for s in sb.CATALOG:
            for key, value, _t, _d in s.items:
                self.assertNotIn(value.lower(), never, f"{s.id} sets {value}")

    def test_protections_are_only_ever_switched_on(self):
        for s in sb.CATALOG:
            for _k, value, _t, data in s.items:
                if value in ("EnableFirewall", "RequireSecuritySignature", "NoLMHash", "UserAuthentication", "EnableScriptBlockLogging"):
                    self.assertEqual(data, 1, (s.id, value))

    def test_audit_guids_are_well_formed_and_unique(self):
        guids = [a.guid for a in sb.AUDIT]
        self.assertEqual(len(guids), len(set(guids)))
        self.assertEqual(len({a.name for a in sb.AUDIT}), len(sb.AUDIT))
        for a in sb.AUDIT:
            self.assertRegex(a.guid, r"^\{0CCE[0-9A-F]{4}-69AE-11D9-BED3-505054503030\}$")
            self.assertTrue(a.success or a.failure, a.name)

    def test_the_audit_guids_are_ones_windows_itself_lists(self):
        if shutil.which("auditpol") is None:
            self.skipTest("auditpol is not available")
        r = subprocess.run(["auditpol", "/list", "/subcategory:*", "/v"], capture_output=True, text=True, timeout=30)
        if r.returncode != 0 or "{0CCE" not in r.stdout:
            self.skipTest("auditpol could not list the subcategories here (needs an elevated prompt?)")
        listed = r.stdout.upper()
        for a in sb.AUDIT:
            self.assertIn(a.guid.upper(), listed, f"{a.name} {a.guid} is not an audit subcategory on this Windows")

    def test_the_readme_documents_every_setting(self):
        readme = (cl.PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        missing = [i for i in sb.ids() if f"`{i}`" not in readme]
        self.assertEqual(missing, [], "add these ids to the security baseline table in README.md")


# ── the plan ─────────────────────────────────────────────────────────────────

class PlanTests(ConfigCase):
    def test_two_gpos_one_for_every_computer_and_one_for_the_domain_controllers(self):
        plan = sb.plan()
        self.assertEqual([g["kind"] for g in plan], [sb.COMPUTERS, sb.DOMAIN_CONTROLLERS])
        self.assertEqual(plan[0]["name"], "ACME Security Baseline - Computers")
        self.assertEqual(plan[0]["target"], "DC=ad,DC=acme,DC=edu")
        self.assertEqual(plan[1]["target"], "OU=Domain Controllers,DC=ad,DC=acme,DC=edu")
        for g in plan:
            self.assertEqual(len(g["rows"]), sum(len(s.items) for s in g["settings"]))

    def test_names_and_targets_follow_the_domain(self):
        cl.load_config()["environment"].update(netbios_name="CONTOSO", domain_name="corp.contoso.com")
        self.assertEqual(sb.plan()[0]["name"], "CONTOSO Security Baseline - Computers")
        self.assertEqual(sb.plan()[1]["target"], "OU=Domain Controllers,DC=corp,DC=contoso,DC=com")

    def test_a_skipped_setting_is_not_planned(self):
        cl.load_config()["security_baseline"]["skip"] = ["smb-signing"]
        values = {v for g in sb.plan() for _k, v, _t, _d in g["rows"]}
        self.assertNotIn("RequireSecuritySignature", values)
        self.assertIn("SMB1", values)

    def test_a_gpo_with_nothing_left_is_not_created(self):
        cl.load_config()["security_baseline"]["skip"] = ["ldap-signing", "zerologon-enforced"]
        self.assertEqual([g["kind"] for g in sb.plan()], [sb.COMPUTERS])
        cl.load_config()["security_baseline"]["skip"] = sb.ids()
        self.assertEqual(sb.plan(), [])

    def test_the_domain_controller_gets_both_gpos_and_a_member_only_the_first(self):
        dc, member = sb.effective_rows(True), sb.effective_rows(False)
        self.assertTrue(set(member) < set(dc))
        self.assertIn("LDAPServerIntegrity", {r[1] for r in dc})
        self.assertNotIn("LDAPServerIntegrity", {r[1] for r in member})

    def test_audit_policy_for_a_member_leaves_out_what_only_a_domain_controller_has(self):
        self.assertTrue(all(not a.dc_only for a in sb.audit_rows(False)))
        self.assertTrue(any(a.dc_only for a in sb.audit_rows(True)))
        self.assertGreater(len(sb.audit_rows(True)), len(sb.audit_rows(False)))
        cl.load_config()["security_baseline"]["skip"] = [sb.AUDIT_ID]
        self.assertEqual(sb.audit_rows(True), [])

    def test_off_unless_the_config_says_so(self):
        self.assertTrue(sb.enabled())
        cfg = copy.deepcopy(SHIPPED)
        del cfg["security_baseline"]
        with m.patch.object(cl, "load_config", return_value=cfg):
            self.assertFalse(sb.enabled())
            self.assertEqual(sb.config(), {"enabled": False, "skip": []})

    def test_the_shipped_config_has_it_off_until_a_live_build_proves_it(self):
        # Decision (2026-12-24): ships OFF; turn it on by default once a build with it on passes `verify`.
        self.assertIs(SHIPPED["security_baseline"]["enabled"], False)
        self.assertEqual(SHIPPED["security_baseline"]["skip"], [])
        with m.patch.object(cl, "load_config", return_value=SHIPPED):
            self.assertFalse(sb.enabled())

    def test_the_docs_say_it_is_pending_a_live_test_and_should_be_turned_on_once_it_passes(self):
        readme = (cl.PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        overview = (cl.PROJECT_ROOT / "Project-Overview.txt").read_text(encoding="utf-8")
        self.assertIn("Off by default, pending a live test", readme)
        self.assertIn("turn it on by default once a build with it on passes `verify`", readme)
        self.assertIn("ON BY DEFAULT", overview, "the roadmap must keep the 'turn it on by default' item")
        self.assertIn("pending a live test", overview)
        self.assertIn("OFF until a live build has proven it", SHIPPED["security_baseline"]["_note"])

    def test_while_it_is_off_the_build_and_verify_ignore_it(self):
        with m.patch.object(cl, "load_config", return_value=SHIPPED):
            self.assertEqual(v.Expectations.from_config().baseline, {"enabled": False})
            self.assertEqual([k for k in v.build_probes(v.Expectations.from_config()) if "baseline" in k or k.endswith("_effective")], [])
            guest = FakeGuest()
            _, text = quiet(sb.configure_security_baseline, run=guest)
        self.assertEqual(guest.calls, [])
        self.assertIn("Disabled", text)

    def test_describe_says_why_it_is_off_and_how_to_try_it(self):
        with m.patch.object(cl, "load_config", return_value=SHIPPED):
            text = "\n".join(sb.describe())
        self.assertIn("is OFF", text)
        self.assertIn("until a live build has proven it", text)
        self.assertIn("baseline apply", text)

    def test_setting_for_finds_the_owner_of_a_value(self):
        self.assertEqual(sb.setting_for(r"HKLM\SYSTEM\CurrentControlSet\Control\Lsa", "NoLMHash").id, "no-lm-hash")
        self.assertIsNone(sb.setting_for("HKLM\\x", "y"))


# ── the scripts ──────────────────────────────────────────────────────────────

class ScriptTests(ConfigCase):
    def test_the_gpo_script_has_every_row_quoted_and_nothing_left_unfilled(self):
        g = sb.plan()[0]
        text = sb.gpo_script(g)
        self.assertIsNone(re.search(r"__[A-Z_]+__", text))
        self.assertIn("'ACME Security Baseline - Computers'", text)
        self.assertIn("'DC=ad,DC=acme,DC=edu'", text)
        self.assertEqual(text.count("|DWord|"), len(g["rows"]))
        self.assertIn(r"'HKLM\SYSTEM\CurrentControlSet\Control\Lsa|LmCompatibilityLevel|DWord|5'", text)
        self.assertIn("smb1-off", text, "the GPO comment lists what it holds")

    def test_the_gpo_script_only_creates_and_sets(self):
        text = sb.gpo_script(sb.plan()[0])
        self.assertRegex(text, r"Set-GPRegistryValue .*-ErrorAction Stop")
        self.assertRegex(text, r"if \(-not \$linked\) \{ New-GPLink")
        self.assertRegex(text, r"if \(-not \(Get-GPO .*New-GPO")
        self.assertNotRegex(text, r"Remove-|Disable-|Stop-|Restart-|Set-ADDefault|Format-")

    def test_a_bad_value_is_reported_not_fatal(self):
        text = sb.gpo_script(sb.plan()[0])
        self.assertIn('"failed|$key|$valueName|"', text)
        self.assertIn('"ok|$key|$valueName"', text)

    def test_the_audit_script_uses_guids(self):
        rows = sb.audit_rows(False)
        text = sb.audit_script(rows)
        self.assertEqual(text.count("{0CCE"), len(rows))
        self.assertIn("'{0CCE923F-69AE-11D9-BED3-505054503030}|true|true'", text)       # Credential Validation: both
        self.assertIn("'{0CCE9217-69AE-11D9-BED3-505054503030}|false|true'", text)      # Account Lockout: failure only
        self.assertIn("auditpol.exe /set", text)
        self.assertNotIn("/clear", text, "never wipe the existing audit policy")
        self.assertNotIn("/restore", text)

    def test_the_scripts_are_in_the_right_folders(self):
        from utils import ps_scripts
        for name in ("guest/security_baseline_gpo", "guest/audit_policy", "probes/dc_baseline", "probes/baseline_effective"):
            self.assertIn(name, ps_scripts.all_scripts())


class ParseTests(unittest.TestCase):
    def test_results_are_split_into_ok_and_failed(self):
        text = "noise\nok|HKLM\\a|x\nfailed|HKLM\\b|y|it broke\n\nok|HKLM\\c|z\n"
        ok, bad = sb.parse_results(text)
        self.assertEqual(ok, [["HKLM\\a", "x"], ["HKLM\\c", "z"]])
        self.assertEqual(bad, [["HKLM\\b", "y", "it broke"]])
        self.assertEqual(sb.parse_results(None), ([], []))

    def test_a_failure_names_the_setting_and_how_to_skip_it(self):
        row = [r"HKLM\SYSTEM\CurrentControlSet\Control\Lsa", "NoLMHash", "access denied"]
        text = sb.explain_failures([row])
        self.assertIn("no-lm-hash", text)
        self.assertIn("access denied", text)
        self.assertIn('"skip"', text)
        self.assertNotIn("skip", sb.explain_failures([["HKLM\\unknown", "Thing", "x"]]).replace('"skip"', ""))


# ── building and applying ────────────────────────────────────────────────────

class FakeGuest:
    """Answers every baseline script the way a healthy guest would, and records what it was asked."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, vm, script):
        self.calls.append((vm, script))
        if "gpupdate" in script:
            return ""
        lines = []
        for row in re.findall(r"'([^']*\|[^']*)'", script):
            parts = row.split("|")
            if row.startswith("{0CCE"):
                lines.append(f"ok|{parts[0]}")
            elif len(parts) == 4:
                if self.fail and parts[1] == self.fail:
                    lines.append(f"failed|{parts[0]}|{parts[1]}|Access is denied")
                else:
                    lines.append(f"ok|{parts[0]}|{parts[1]}")
        return "\n".join(lines)


class ConfigureTests(ConfigCase):
    def configure(self, guest, **kw):
        return quiet(sb.configure_security_baseline, run=guest, **kw)

    def test_the_order_is_gpos_then_audit_then_a_policy_refresh(self):
        guest = FakeGuest()
        self.configure(guest)
        steps = [(vm, "gpo" if "New-GPO" in s else "audit" if "auditpol" in s else "refresh") for vm, s in guest.calls]
        self.assertEqual(steps, [(DC, "gpo"), (DC, "gpo"), (DC, "audit"), (WS, "audit"), (DC, "refresh"), (WS, "refresh")])

    def test_only_the_domain_controller_creates_gpos(self):
        guest = FakeGuest()
        self.configure(guest)
        self.assertTrue(all(vm == DC for vm, s in guest.calls if "New-GPO" in s))

    def test_the_workstation_is_not_given_domain_controller_audit_policy(self):
        guest = FakeGuest()
        self.configure(guest)
        ws_audit = next(s for vm, s in guest.calls if vm == WS and "auditpol" in s)
        dc_audit = next(s for vm, s in guest.calls if vm == DC and "auditpol" in s)
        self.assertNotIn("{0CCE9242-", ws_audit)               # Kerberos Authentication Service
        self.assertIn("{0CCE9242-", dc_audit)

    def test_a_value_that_cannot_be_set_stops_the_build_and_says_how_to_skip_it(self):
        guest = FakeGuest(fail="NoLMHash")
        with self.assertRaises(RuntimeError) as ctx:
            self.configure(guest)
        self.assertIn("no-lm-hash", str(ctx.exception))
        self.assertIn("Access is denied", str(ctx.exception))
        self.assertFalse(any("auditpol" in s for _vm, s in guest.calls), "nothing after the failure")

    def test_a_failed_audit_policy_is_reported_with_the_vm(self):
        def guest(vm, script):
            return "failed|{0CCE923F-69AE-11D9-BED3-505054503030}|Error 0x00000057" if "auditpol" in script else FakeGuest()(vm, script)
        with self.assertRaises(RuntimeError) as ctx:
            self.configure(guest)
        self.assertIn(DC, str(ctx.exception))

    def test_disabled_does_nothing(self):
        cl.load_config()["security_baseline"]["enabled"] = False
        guest = FakeGuest()
        _, text = self.configure(guest)
        self.assertEqual(guest.calls, [])
        self.assertIn("Disabled", text)

    def test_skipping_the_audit_set_leaves_only_the_gpos_and_the_refresh(self):
        cl.load_config()["security_baseline"]["skip"] = [sb.AUDIT_ID]
        guest = FakeGuest()
        self.configure(guest)
        self.assertFalse(any("auditpol" in s for _vm, s in guest.calls))
        self.assertEqual(sum("New-GPO" in s for _vm, s in guest.calls), 2)

    def test_it_is_safe_to_run_again(self):
        first, second = FakeGuest(), FakeGuest()
        self.configure(first)
        self.configure(second)
        self.assertEqual(first.calls, second.calls)


class ApplyToLabTests(ConfigCase):
    def facts(self, **states):
        states = {DC: "Running", WS: "Running", **states}
        return {"vms": [{"Name": n, "State": s, "Owned": True} for n, s in states.items() if s]}

    def apply(self, facts, guest=None):
        guest = guest or FakeGuest()
        rc, text = quiet(sb.apply_to_lab, facts=facts, run=guest)
        return rc, text, guest

    def test_a_running_lab_gets_the_baseline(self):
        rc, _, guest = self.apply(self.facts())
        self.assertEqual(rc, 0)
        self.assertEqual({vm for vm, _s in guest.calls}, {DC, WS})

    def test_a_stopped_domain_controller_changes_nothing(self):
        rc, text, guest = self.apply(self.facts(**{DC: "Off"}))
        self.assertEqual((rc, guest.calls), (1, []))
        self.assertIn("must exist, belong to this lab and be running", text)

    def test_a_vm_that_is_not_ours_is_not_touched(self):
        facts = self.facts()
        facts["vms"][0]["Owned"] = False
        rc, _, guest = self.apply(facts)
        self.assertEqual((rc, guest.calls), (1, []))

    def test_a_stopped_workstation_is_skipped_with_a_note(self):
        rc, text, guest = self.apply(self.facts(**{WS: "Off"}))
        self.assertEqual(rc, 0)
        self.assertNotIn(WS, {vm for vm, _s in guest.calls})
        self.assertIn(f"{WS} is not running", text)

    def test_disabled_in_the_config_refuses(self):
        cl.load_config()["security_baseline"]["enabled"] = False
        rc, _, guest = self.apply(self.facts())
        self.assertEqual((rc, guest.calls), (1, []))


class ShowTests(ConfigCase):
    def test_it_lists_every_setting_with_its_reason_and_every_audit_subcategory(self):
        text = "\n".join(sb.describe())
        for s in sb.CATALOG:
            self.assertIn(s.id, text)
            self.assertIn(s.why, text)
        for a in sb.AUDIT:
            self.assertIn(a.name, text)
        self.assertIn("is ON", text)

    def test_skipped_settings_are_marked(self):
        cl.load_config()["security_baseline"]["skip"] = ["smb-signing", sb.AUDIT_ID]
        text = "\n".join(sb.describe())
        self.assertIn("(skipped) smb-signing", text)
        self.assertIn("(skipped)", text.split("Advanced audit policy")[1].splitlines()[0])

    def test_the_command_is_read_only_and_needs_no_host(self):
        import main
        with m.patch("core.preflight.host_facts", side_effect=AssertionError("must not read the host")):
            rc, text = quiet(main.run_command, main.build_parser().parse_args(["baseline"]))
        self.assertEqual(rc, 0)
        self.assertIn("smb-signing", text)

    def test_a_wrong_action_is_explained(self):
        import main
        rc, text = quiet(main.run_command, main.build_parser().parse_args(["baseline", "remove"]))
        self.assertEqual(rc, 1)
        self.assertIn("unknown baseline action 'remove'", text)

    def test_apply_goes_to_the_lab(self):
        import main
        with m.patch.object(sb, "apply_to_lab", return_value=0) as apply:
            quiet(main.run_command, main.build_parser().parse_args(["baseline", "apply"]))
        apply.assert_called_once_with()


# ── the build ────────────────────────────────────────────────────────────────

class BuildTests(unittest.TestCase):
    def test_the_baseline_is_its_own_phase_after_group_policy_and_before_the_final_checks(self):
        import core.environment_builder as eb
        seen = []
        with m.patch.object(eb, "_run_phase", side_effect=lambda title, func: seen.append(title)), \
                contextlib.redirect_stdout(io.StringIO()):
            eb.build_lab()
        self.assertEqual(seen[seen.index("Group Policy"):], ["Group Policy", "Security Baseline", "Post Validation"])

    def test_the_phase_runs_the_baseline(self):
        import core.environment_builder as eb
        with m.patch.object(eb, "configure_security_baseline") as run:
            eb.apply_security_baseline()
        run.assert_called_once_with()


# ── verify ───────────────────────────────────────────────────────────────────

class VerifyTests(unittest.TestCase):
    EXP = tv.EXP

    def results(self, key, mutate=lambda t: t):
        make, evaluator = tv.GOOD[key]
        text = mutate(make())
        return evaluator(text, self.EXP), text

    def fails(self, key, mutate):
        res, text = self.results(key, mutate)
        self.assertNotEqual(text, tv.GOOD[key][0](), "the mutation changed nothing")
        return " | ".join(f"{r.name}: {r.detail}" for r in res if r.status == "FAIL")

    def test_a_correct_lab_passes(self):
        for key in ("dc_baseline", "dc_effective", "ws_effective"):
            res, _ = self.results(key)
            self.assertTrue(res, key)
            self.assertEqual([r for r in res if r.status != "PASS"], [], key)

    def test_a_missing_gpo_is_a_failure_that_says_how_to_fix_it(self):
        name = self.EXP.baseline["gpos"][0]["name"]
        found = self.fails("dc_baseline", lambda t: t.replace(f"bgpo|{name}|True|True", f"bgpo|{name}|False|False"))
        self.assertIn("python main.py baseline apply", found)

    def test_an_unlinked_gpo_fails(self):
        name = self.EXP.baseline["gpos"][1]["name"]
        self.assertIn("not linked", self.fails("dc_baseline", lambda t: t.replace(f"bgpo|{name}|True|True", f"bgpo|{name}|True|False")))

    def test_a_gpo_value_that_drifted_or_vanished_fails(self):
        found = self.fails("dc_baseline", lambda t: t.replace("|RequireSecuritySignature|1", "|RequireSecuritySignature|0"))
        self.assertIn("RequireSecuritySignature='0'", found)
        found = self.fails("dc_baseline", lambda t: "\n".join(ln for ln in t.splitlines() if "|NoLMHash|" not in ln))
        self.assertIn("NoLMHash='MISSING'", found)

    def test_a_value_not_in_effect_on_a_computer_fails_and_says_how_to_refresh(self):
        found = self.fails("ws_effective", lambda t: t.replace("|LmCompatibilityLevel|5", "|LmCompatibilityLevel|MISSING"))
        self.assertIn("LmCompatibilityLevel", found)
        self.assertIn("gpupdate /force", found)

    def test_audit_policy_that_differs_fails_on_the_right_machine(self):
        found = self.fails("dc_effective", lambda t: t.replace("{0CCE923F-69AE-11D9-BED3-505054503030}|Success and Failure",
                                                               "{0CCE923F-69AE-11D9-BED3-505054503030}|No Auditing"))
        self.assertIn("Credential Validation='No Auditing'", found)
        self.assertIn(self.EXP.dc_vm, found)
        found = self.fails("ws_effective", lambda t: "\n".join(ln for ln in t.splitlines() if "baudit|{0CCE9215" not in ln))
        self.assertIn("Logon='MISSING'", found)

    def test_the_workstation_is_not_expected_to_have_domain_controller_audit_policy(self):
        text = tv.GOOD["ws_effective"][0]()
        self.assertNotIn("{0CCE9242-", text)
        self.assertEqual([r for r in v.eval_ws_effective(text, self.EXP) if r.status != "PASS"], [])

    def test_the_probes_are_rendered_for_the_right_machines(self):
        probes = v.build_probes(self.EXP)
        self.assertIn("'ACME Security Baseline - Computers|DC=ad,DC=acme,DC=edu'", probes["dc_baseline"])
        self.assertIn("LDAPServerIntegrity", probes["dc_effective"])
        self.assertNotIn("LDAPServerIntegrity", probes["ws_effective"])
        self.assertIsNone(re.search(r"__[A-Z_]+__", "".join(probes.values())))

    def test_a_lab_without_the_baseline_is_not_checked_for_it(self):
        with m.patch.object(cl, "get_security_baseline_config", return_value={"enabled": False, "skip": []}):
            exp = v.Expectations.from_config()
        self.assertEqual(exp.baseline, {"enabled": False})
        self.assertNotIn("dc_baseline", v.build_probes(exp))
        self.assertNotIn("ws_effective", v.build_probes(exp))

    def test_skipped_settings_are_not_expected(self):
        with m.patch.object(cl, "get_security_baseline_config", return_value={"enabled": True, "skip": ["smb-signing", sb.AUDIT_ID]}):
            exp = v.Expectations.from_config()
        values = {r[1] for r in exp.baseline["dc_rows"]}
        self.assertNotIn("RequireSecuritySignature", values)
        self.assertEqual(exp.baseline["dc_audit"], [])
        self.assertNotIn("0CCE", v.build_probes(exp)["dc_effective"])

    def test_the_new_probes_only_read(self):
        from utils import ps_scripts
        for name in ("probes/dc_baseline", "probes/baseline_effective"):
            body = "\n".join(ln for ln in ps_scripts.path_of(name).read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#"))
            self.assertIsNone(re.search(r"\b(Set|New|Add|Remove|Restart|Stop|Start|Enable|Disable)-[A-Za-z]+", body), name)
            self.assertNotIn("/set", body)


# ── the config check ─────────────────────────────────────────────────────────

class ConfigCheckTests(unittest.TestCase):
    def errors(self, **section):
        cfg = copy.deepcopy(SHIPPED)
        cfg["security_baseline"] = section
        return [i for i in config_check.validate(cfg) if i.level == "ERROR"], [i for i in config_check.validate(cfg) if i.level == "WARN"]

    def test_the_shipped_section_is_clean(self):
        self.assertEqual(config_check.validate(SHIPPED), [])

    def test_a_misspelled_id_is_an_error_that_lists_the_real_ones(self):
        errors, _ = self.errors(enabled=True, skip=["smb-signin"])
        self.assertEqual(len(errors), 1)
        self.assertIn("smb-signing", errors[0].message)

    def test_wrong_shapes_are_errors(self):
        self.assertTrue(self.errors(enabled="yes")[0])
        self.assertTrue(self.errors(enabled=True, skip="smb-signing")[0])
        cfg = copy.deepcopy(SHIPPED)
        cfg["security_baseline"] = ["smb-signing"]
        self.assertTrue([i for i in config_check.validate(cfg) if i.level == "ERROR"])

    def test_skipping_everything_is_a_warning(self):
        errors, warns = self.errors(enabled=True, skip=sb.ids())
        self.assertEqual(errors, [])
        self.assertEqual(len(warns), 1)

    def test_no_section_is_fine(self):
        cfg = copy.deepcopy(SHIPPED)
        del cfg["security_baseline"]
        self.assertEqual(config_check.validate(cfg), [])

    def test_the_old_unused_audit_list_is_gone(self):
        self.assertNotIn("audit_policy", SHIPPED["gpo"])


if __name__ == "__main__":
    unittest.main()
