"""
The PowerShell lives in scripts/*.ps1 (utils/ps_scripts.py loads it).  These tests keep that
tidy and safe: a strict loader, a header on every script, no orphan or missing scripts,
read-only probes that really are read-only, and no password literals.
"""
import re
import tempfile
import unittest
import unittest.mock as m
from pathlib import Path

import config_loader as cl
from utils import ps_scripts as ps

ROOT = cl.PROJECT_ROOT
SCRIPTS = ps.all_scripts()


def fragments():
    return [s for s in SCRIPTS if Path(s).name.startswith("_")]


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        patch = m.patch.object(ps, "SCRIPTS_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, name, text):
        p = self.dir / f"{name}.ps1"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_substitutes_every_placeholder(self):
        self.write("a", "Write-Output '__ONE__ and __TWO__ and __ONE__'")
        self.assertEqual(ps.render("a", one="1", two="2").rstrip(), "Write-Output '1 and 2 and 1'")

    def test_a_missing_value_is_an_error(self):
        self.write("a", "__ONE__ __TWO__")
        with self.assertRaises(ps.ScriptError) as ctx:
            ps.render("a", one="1")
        self.assertIn("__TWO__", str(ctx.exception))

    def test_a_value_with_no_placeholder_is_an_error(self):          # catches typos in the Python call
        self.write("a", "__ONE__")
        with self.assertRaises(ps.ScriptError):
            ps.render("a", one="1", oen="x")

    def test_unknown_script_is_an_error(self):
        with self.assertRaises(ps.ScriptError):
            ps.render("nope")

    def test_longer_placeholder_names_are_not_confused_with_shorter_ones(self):
        self.write("a", "__DOMAIN__ / __DOMAIN_DN__")
        self.assertEqual(ps.render("a", domain="d", domain_dn="dn").rstrip(), "d / dn")

    def test_values_are_inserted_verbatim_even_with_backslashes_and_dollars(self):
        self.write("a", "$p = '__PATH__'")
        self.assertEqual(ps.render("a", path=r"C:\x\$y\1").rstrip(), r"$p = 'C:\x\$y\1'")

    def test_a_placeholder_may_be_called_name(self):
        self.write("a", '$n = "__NAME__"')
        self.assertEqual(ps.render("a", name="AcmeRtr01").rstrip(), '$n = "AcmeRtr01"')

    def test_the_documentation_header_is_not_sent_to_the_vm(self):
        self.write("a", "# purpose\n# Runs on: guest\n\nWrite-Output 1\n# a comment in the body stays\nWrite-Output 2\n")
        text = ps.render("a")
        self.assertTrue(text.startswith("Write-Output 1"))
        self.assertIn("# a comment in the body stays", text)

    def test_include_pulls_in_a_fragment_without_its_header(self):
        self.write("_frag", "# header that must not leak\n# Runs on: guest (fragment)\n\nGet-Date")
        self.write("a", "# top\n#include _frag\nWrite-Output done")
        text = ps.render("a")
        self.assertIn("Get-Date", text)
        self.assertNotIn("must not leak", text)
        self.assertIn("Write-Output done", text)

    def test_fragments_may_not_contain_placeholders(self):
        self.write("_frag", "Get-Item __X__")
        self.write("a", "#include _frag")
        with self.assertRaises(ps.ScriptError):
            ps.load("a")


class RepositoryScriptTests(unittest.TestCase):
    def test_there_are_scripts(self):
        self.assertGreater(len(SCRIPTS), 15)

    def test_every_script_has_a_header_and_is_ascii(self):
        for name in SCRIPTS:
            text = ps.path_of(name).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# "), f"{name}: first line must be a '# purpose' comment")
            self.assertIn("# Runs on:", text.split("\n\n", 1)[0], f"{name}: header must say where it runs")
            self.assertTrue(text.isascii(), f"{name}: keep scripts ASCII (PowerShell 5.1 reads them without a BOM)")

    def test_no_script_is_orphaned_and_every_render_call_has_a_script(self):
        src = "\n".join(p.read_text(encoding="utf-8") for folder in ("core", "domain", "infrastructure", "utils")
                        for p in (ROOT / folder).glob("*.py") if p.name != "ps_scripts.py")
        used = set(re.findall(r"""render\(\s*["']([a-z_/0-9]+)["']""", src))
        used |= set(re.findall(r"""["']((?:host|guest|probes)/[a-z_0-9]+)["']""", src))   # e.g. a name kept in a lookup table
        used |= set(re.findall(r"""#include\s+(\S+)""", "\n".join(ps.path_of(s).read_text(encoding="utf-8") for s in SCRIPTS)))
        self.assertEqual(sorted(used - set(SCRIPTS)), [], "render()/#include refers to a script that does not exist")
        self.assertEqual(sorted(set(SCRIPTS) - used), [], "script is never used by any module (delete it or wire it in)")

    def test_every_script_renders_when_given_exactly_its_placeholders(self):
        for name in SCRIPTS:
            tokens = {t.strip("_").lower(): "1" for t in ps.placeholders(name)}
            text = ps.render(name, **tokens)             # raises on any mismatch
            self.assertFalse(text.lstrip().startswith("#"), f"{name}: a header comment leaked into the rendered script")
            self.assertNotIn("#include", text, name)

    def test_probes_are_read_only(self):
        changing = re.compile(r"\b(Set|New|Add|Remove|Restart|Stop|Start|Install|Uninstall|Enable|Disable|Rename|Move|"
                              r"Clear|Reset|Resume|Suspend|Format|Initialize|Mount|Dismount|Grant|Revoke)-[A-Za-z]+", re.I)
        # every probe, plus any other script (e.g. a host query) whose header promises "(read-only)"
        claims = [s for s in SCRIPTS if "(read-only)" in ps.path_of(s).read_text(encoding="utf-8").split("\n\n", 1)[0]]
        probes = sorted(set(s for s in SCRIPTS if s.startswith("probes/")) | set(claims))
        self.assertGreaterEqual(len(probes), 6)
        self.assertIn("host/verify_vms", probes)
        self.assertIn("host/host_facts", probes)
        for name in probes:
            body = "\n".join(ln for ln in ps.path_of(name).read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#"))
            self.assertIsNone(changing.search(body), f"{name} contains a state-changing cmdlet")

    def test_probes_live_in_the_probes_folder_and_changers_do_not(self):
        for name in SCRIPTS:
            text = ps.path_of(name).read_text(encoding="utf-8")
            if "(read-only)" in text.split("\n\n", 1)[0]:
                self.assertTrue(name.startswith(("probes/", "host/")), f"{name} claims read-only but is in guest/")

    def test_no_script_embeds_a_password(self):
        literal = re.compile(r"""ConvertTo-SecureString\s+["'][^"'_$]""", re.I)
        for name in SCRIPTS:
            self.assertIsNone(literal.search(ps.path_of(name).read_text(encoding="utf-8")),
                              f"{name}: passwords must be passed in as placeholders, never written in a script")

    def test_fragments_are_static_and_included_somewhere(self):
        for name in fragments():
            self.assertEqual(ps.placeholders(name), set(), name)


class ModulesRenderTests(unittest.TestCase):
    def test_python_modules_no_longer_embed_large_powershell(self):
        offenders = []
        for folder in ("core", "domain", "infrastructure"):
            for p in (ROOT / folder).glob("*.py"):
                text = p.read_text(encoding="utf-8")
                for const in re.findall(r"^(_?[A-Z][A-Z_]*_(?:PS|PROBE)) = ", text, re.M):
                    offenders.append(f"{folder}/{p.name}:{const}")
        self.assertEqual(offenders, [], "move this PowerShell into scripts/ and load it with render()")


if __name__ == "__main__":
    unittest.main()
