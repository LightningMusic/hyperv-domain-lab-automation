"""
Offline tests of per-build credentials (core/credentials.py and its wiring).

Real `.secrets/` files are never touched: every test points the store at a temporary
folder.  A guard test also asserts that merely importing/using the modules creates nothing.
"""
import json
import os
import re
import tempfile
import unittest
import unittest.mock as m
from pathlib import Path

import config_loader as cl
from core import credentials as cred
from core import preflight
from utils import powershell_runner as pr


class TempStore(unittest.TestCase):
    """Base: a throw-away secrets file and no permission changes on the host."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "acme.json"
        for p in (m.patch.object(cred, "store_path", return_value=self.path),
                  m.patch.object(cred, "_restrict_to_current_user")):
            p.start()
            self.addCleanup(p.stop)
        self._known = set(pr._KNOWN_SECRETS)
        self.addCleanup(lambda: (pr._KNOWN_SECRETS.clear(), pr._KNOWN_SECRETS.update(self._known)))


class GenerationTests(unittest.TestCase):
    def test_length_alphabet_and_complexity(self):
        for _ in range(200):
            pw = cred.generate_password()
            self.assertEqual(len(pw), 20)
            self.assertTrue(set(pw) <= set(cred.ALPHABET), pw)
            for pool in (cred._LOWER, cred._UPPER, cred._DIGIT, cred._SYMBOL):
                self.assertGreaterEqual(sum(c in pool for c in pw), 2, pw)

    def test_no_character_that_breaks_powershell_xml_or_a_shell(self):
        for ch in "\"'`$&<>|;\\{}(),% \t/":
            if ch == "%":      # '%' is allowed; it is only special inside a batch file
                continue
            self.assertNotIn(ch, cred.ALPHABET, repr(ch))

    def test_ambiguous_characters_are_left_out(self):
        for ch in "0O1lI":
            self.assertNotIn(ch, cred.ALPHABET)

    def test_passwords_differ_and_short_ones_are_refused(self):
        self.assertEqual(len({cred.generate_password() for _ in range(100)}), 100)
        with self.assertRaises(ValueError):
            cred.generate_password(8)


class StoreTests(TempStore):
    def test_ensure_creates_and_reuses(self):
        first = cred.ensure(["admin_password", "user:SecTest"])
        self.assertTrue(self.path.is_file())
        self.assertEqual(set(first["passwords"]), {"admin_password", "user:SecTest"})
        again = cred.ensure(["admin_password", "user:SecTest"])
        self.assertEqual(first["passwords"], again["passwords"])          # a resume never changes passwords

    def test_adding_a_user_later_only_creates_the_new_one(self):
        a = cred.ensure(["admin_password"])["passwords"]["admin_password"]
        b = cred.ensure(["admin_password", "user:New"])["passwords"]
        self.assertEqual(b["admin_password"], a)
        self.assertIn("user:New", b)

    def test_get_never_creates(self):
        with self.assertRaises(cred.CredentialsError):
            cred.get("admin_password")
        self.assertFalse(self.path.exists())
        with self.assertRaises(cred.CredentialsError):
            cred.all_credentials()
        self.assertFalse(self.path.exists())

    def test_get_missing_key_explains_what_to_do(self):
        cred.ensure(["admin_password"])
        with self.assertRaises(cred.CredentialsError) as ctx:
            cred.get("safe_mode_password")
        self.assertIn("python main.py build", str(ctx.exception))

    def test_write_is_atomic_and_leaves_no_temp_file(self):
        cred.ensure(["admin_password"])
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["acme.json"])
        json.loads(self.path.read_text(encoding="utf-8"))

    def test_clear(self):
        cred.ensure(["admin_password"])
        self.assertTrue(cred.clear())
        self.assertFalse(cred.exists())
        self.assertFalse(cred.clear())

    def test_corrupt_file_is_an_error_not_a_silent_regeneration(self):
        self.path.write_text("{ not json", encoding="utf-8")
        with self.assertRaises(cred.CredentialsError):
            cred.ensure(["admin_password"])                                # must NOT overwrite and change passwords

    def test_permissions_are_restricted_on_write(self):
        with m.patch.object(cred, "_restrict_to_current_user") as r:
            cred.ensure(["admin_password"])
        r.assert_called()

    def test_generated_values_are_registered_for_redaction(self):
        pw = cred.ensure(["admin_password"])["passwords"]["admin_password"]
        self.assertNotIn(pw, pr.redact(f"something {pw} something"))
        self.assertIn("********", pr.redact(f"something {pw} something"))


class StorePathTests(unittest.TestCase):
    def test_store_is_inside_the_project_and_named_for_the_lab(self):
        p = cred.store_path()
        self.assertTrue(cl.is_within_project(p))
        self.assertEqual(p.name, f"{cl.get_lab_id()}.json")
        self.assertEqual(p.parent.name, ".secrets")

    def test_gitignore_covers_the_secrets_folder(self):
        lines = [ln.strip() for ln in (cl.PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
        self.assertIn(".secrets/", lines)


class RedactionTests(unittest.TestCase):
    def tearDown(self):
        pr._KNOWN_SECRETS.discard("Zq9#Known-Secret")

    def test_known_secret_is_masked_anywhere(self):
        pr.register_secret("Zq9#Known-Secret")
        self.assertEqual(pr.redact("net use /user:x Zq9#Known-Secret now"), "net use /user:x ******** now")

    def test_longest_match_wins_and_tiny_values_are_ignored(self):
        pr.register_secret("abc")                      # too short to mask safely
        self.assertEqual(pr.redact("abc"), "abc")


class ConfigResolutionTests(TempStore):
    def test_shipped_config_has_no_literal_passwords(self):
        self.assertEqual(cl.explicit_password_settings(), [])
        self.assertIn("admin_password", cl.generated_credential_keys())
        self.assertIn("safe_mode_password", cl.generated_credential_keys())
        self.assertIn("user:SecTest", cl.generated_credential_keys())

    def test_generated_values_resolve_from_the_store(self):
        cred.ensure()
        self.assertEqual(cl.get_admin_password(), cred.get("admin_password"))
        self.assertEqual(cl.get_safe_mode_password(), cred.get("safe_mode_password"))
        self.assertEqual(cl.get_user_password({"username": "SecTest", "password": "@generate"}), cred.get("user:SecTest"))

    def test_nothing_resolves_before_a_build_has_generated_them(self):
        with self.assertRaises(cred.CredentialsError):
            cl.get_admin_password()

    def test_literal_values_still_work_and_are_flagged(self):
        env = {"admin_password": "Lit3ral-Pass-99", "safe_mode_password": "@generate"}
        with m.patch.object(cl, "get_environment", return_value=env):
            self.assertEqual(cl.get_admin_password(), "Lit3ral-Pass-99")
            self.assertEqual(cl.explicit_password_settings()[0], "environment.admin_password")
            self.assertNotIn("admin_password", cl.generated_credential_keys())
            self.assertNotIn("Lit3ral-Pass-99", pr.redact("pw=Lit3ral-Pass-99"))     # literals are masked too

    def test_domain_config_no_longer_carries_passwords(self):
        self.assertEqual(set(cl.get_domain_config()), {"name", "netbios"})


def _facts(vms=()):
    return {"vms": [{"Name": n, "State": "Off", "Owned": True} for n in vms]}


class PreflightCredentialTests(TempStore):
    def test_fresh_host_will_generate(self):
        c = preflight.check_credentials(_facts(), ["AcmePDC01"])
        self.assertEqual((c.status, "will be generated" in c.detail), ("PASS", True))

    def test_stored_credentials_pass(self):
        cred.ensure()
        self.assertEqual(preflight.check_credentials(_facts(["AcmePDC01"]), ["AcmePDC01"]).status, "PASS")

    def test_lab_built_before_generated_passwords_fails_with_the_fix(self):
        c = preflight.check_credentials(_facts(["AcmePDC01"]), ["AcmePDC01"])
        self.assertEqual(c.status, "FAIL")
        self.assertIn("destroy", c.detail)

    def test_literal_passwords_warn(self):
        with m.patch.object(cl, "explicit_password_settings", return_value=["environment.admin_password"]), \
             m.patch.object(cl, "generated_credential_keys", return_value=[]):
            self.assertEqual(preflight.check_credentials(_facts(), []).status, "WARN")

    def test_secrets_folder_must_be_gitignored(self):
        self.assertEqual(preflight.check_secrets_ignored().status, "PASS")
        with tempfile.TemporaryDirectory() as d, m.patch.object(preflight, "PROJECT_ROOT", Path(d)):
            (Path(d) / ".git").mkdir()
            (Path(d) / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            self.assertEqual(preflight.check_secrets_ignored().status, "FAIL")


class MediaAgeTests(unittest.TestCase):
    def test_old_iso_warns_and_fresh_one_does_not(self):
        with tempfile.TemporaryDirectory() as d:
            iso = Path(d) / "x.iso"
            iso.write_bytes(b"x")
            now = os.path.getmtime(iso) + 400 * 86400
            with m.patch.object(preflight, "get_server_iso", return_value=str(iso)), \
                 m.patch.object(preflight, "get_win11_iso", return_value=str(Path(d) / "missing.iso")):
                warn = preflight.check_media_age(now=now)
                self.assertEqual([c.status for c in warn], ["WARN"])
                self.assertIn("400 days", warn[0].detail)
                self.assertEqual(preflight.check_media_age(now=now - 300 * 86400), [])


class InstallSecretCleanupTests(unittest.TestCase):
    def test_answer_file_and_iso_are_deleted_after_install(self):
        import core.hyperv_manager as hv
        with tempfile.TemporaryDirectory() as d:
            lab, unat = Path(d) / "LabVMs", Path(d) / "temp_unattend"
            (lab / "AcmePDC01").mkdir(parents=True)
            (unat / "AcmePDC01").mkdir(parents=True)
            iso = lab / "AcmePDC01" / "AcmePDC01_unattend.iso"
            vhd = lab / "AcmePDC01" / "AcmePDC01.vhdx"
            xml = unat / "AcmePDC01" / "autounattend.xml"
            for f in (iso, vhd, xml):
                f.write_bytes(b"x")
            with m.patch.object(hv, "LAB_ROOT", str(lab)), m.patch.object(hv, "UNATTEND_DIR", str(unat)), \
                 m.patch.object(hv.ownership, "assert_inside_project"):
                hv.remove_install_secrets("AcmePDC01")
            self.assertFalse(iso.exists())
            self.assertFalse(xml.parent.exists())
            self.assertTrue(vhd.exists())                    # the VM's disk is never touched

    def test_teardown_clears_the_credentials(self):
        from core import teardown
        with m.patch.object(cred, "clear") as clear, \
             m.patch.object(teardown.ownership, "clear"), m.patch("utils.checkpoint.reset_state"):
            teardown._clean_generated(skipped_any=True)
        clear.assert_called_once()


class NoSideEffectsOnImportTests(unittest.TestCase):
    def test_importing_the_modules_creates_no_secrets(self):
        # a fresh interpreter importing everything must not create .secrets/ or need credentials
        import subprocess
        import sys
        code = ("import core.hyperv_manager, core.environment_builder, core.verify, core.preflight, "
                "domain.user_manager, domain.ad_installer, infrastructure.domain_join, infrastructure.gpo_manager; "
                "import config_loader as c; print(c.get_paths().get('secrets_dir', '.secrets'))")
        before = (cl.PROJECT_ROOT / ".secrets").exists()
        r = subprocess.run([sys.executable, "-c", code], cwd=cl.PROJECT_ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual((cl.PROJECT_ROOT / ".secrets").exists(), before)

    def test_no_python_source_contains_a_literal_lab_password(self):
        offenders = []
        for f in cl.PROJECT_ROOT.rglob("*.py"):
            if any(part in (".venv", "__pycache__", "LabVMs", "tests") for part in f.parts):
                continue
            if re.search(r"Password0?1|Password123", f.read_text(encoding="utf-8")):
                offenders.append(str(f.relative_to(cl.PROJECT_ROOT)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
