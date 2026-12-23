"""
Syntax-check the PowerShell this tool sends to the host and into guests, using PowerShell's
own parser.  Nothing is executed and no VM is needed; a typo that would otherwise only
surface in the middle of a build (or a verify) fails here instead.  Windows only.
"""
import os
import subprocess
import sys
import unittest

from core import verify as v
from utils import ps_scripts
from utils.powershell_runner import child_env

_PARSE = (
    "$e = $null; $t = $null; "
    "[void][System.Management.Automation.Language.Parser]::ParseInput($env:PS_UNDER_TEST, [ref]$t, [ref]$e); "
    "foreach ($x in $e) { 'line ' + $x.Extent.StartLineNumber + ': ' + $x.Message }"
)


def syntax_errors(script: str) -> list:
    env = child_env()
    env["PS_UNDER_TEST"] = script
    r = subprocess.run(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _PARSE],
                       capture_output=True, text=True, env=env, timeout=120)
    if r.returncode != 0 and not r.stdout.strip():
        raise RuntimeError(f"parser did not run: {r.stderr.strip()[:300]}")
    return [line for line in r.stdout.splitlines() if line.strip()]


@unittest.skipUnless(sys.platform == "win32" and os.path.exists(os.path.expandvars(r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe")),
                     "needs Windows PowerShell")
class PowerShellSyntaxTests(unittest.TestCase):
    def test_the_checker_itself_catches_errors(self):
        self.assertTrue(syntax_errors('if ($x { "missing paren" '))
        self.assertEqual(syntax_errors('if ($x) { "fine" }'), [])

    def test_every_script_file_parses(self):
        # placeholders get a dummy value: this checks structure, not the values
        for name in ps_scripts.all_scripts():
            text = ps_scripts.load(name)
            dummy = ps_scripts._TOKEN.sub("1", text)
            self.assertEqual(syntax_errors(dummy), [], f"scripts/{name}.ps1")

    def test_every_verify_probe_parses_with_real_values(self):
        for name, script in v.build_probes(v.Expectations.from_config()).items():
            self.assertEqual(syntax_errors(script), [], f"verify probe '{name}'")


if __name__ == "__main__":
    unittest.main()
