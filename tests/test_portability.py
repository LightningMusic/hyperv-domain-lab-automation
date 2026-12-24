"""
Things GitHub's CI found that a developer's own machine hides:

* output redirected on Windows gets a legacy code page (cp1252) that cannot encode the emoji the
  commands print, so `python main.py verify > report.txt` died with UnicodeEncodeError;
* the CI runner keeps the project on D: and the temp folder on C:, and os.path.relpath raises
  ValueError between drives.

Both are reproduced here on any machine.
"""
import io
import os
import subprocess
import sys
import unittest
import unittest.mock as m

import config_loader as cl
from core import preflight


class OutputEncodingTests(unittest.TestCase):
    def test_a_command_survives_a_legacy_code_page(self):
        # the faithful reproduction: a fresh interpreter whose stdout is a pipe forced to cp1252
        env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        r = subprocess.run([sys.executable, "-c", "import main; print('\\U0001F4F8 Snapshot')"], cwd=cl.PROJECT_ROOT, env=env,
                           capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr.decode("cp1252", "replace")[-600:])
        self.assertIn(b"Snapshot", r.stdout)

    def test_an_unencodable_character_becomes_a_question_mark_not_a_crash(self):
        import main
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="cp1252", write_through=True)
        with m.patch.object(sys, "stdout", stream), m.patch.object(sys, "stderr", stream):
            main._never_crash_on_output()
            print("\U0001F4F8 ok")
        self.assertEqual(buffer.getvalue().strip(), b"? ok")

    def test_a_stream_that_cannot_be_reconfigured_is_left_alone(self):
        import main
        with m.patch.object(sys, "stdout", io.StringIO()), m.patch.object(sys, "stderr", io.StringIO()):
            main._never_crash_on_output()                          # must not raise


class DifferentDriveTests(unittest.TestCase):
    def test_a_path_on_another_drive_is_shown_as_it_is(self):
        with m.patch("os.path.relpath", side_effect=ValueError("path is on mount 'C:', start on mount 'D:'")):
            self.assertEqual(preflight._shown_path(r"C:\Temp\acme.json"), r"C:\Temp\acme.json")

    def test_a_path_inside_the_project_is_shown_relative(self):
        self.assertEqual(preflight._shown_path(cl.PROJECT_ROOT / "install_media" / "x.iso"), os.path.join("install_media", "x.iso"))

    def test_the_credentials_check_does_not_care_where_the_store_is(self):
        with m.patch("core.credentials.exists", return_value=True), \
                m.patch("core.credentials.store_path", return_value=r"Z:\elsewhere\acme.json"), \
                m.patch("os.path.relpath", side_effect=ValueError("different drives")):
            check = preflight.check_credentials({"vms": []}, ["AcmePDC01"])
        self.assertEqual(check.status, "PASS")
        self.assertIn("elsewhere", check.detail)


if __name__ == "__main__":
    unittest.main()
