"""The job agent's sandbox (ci/claude-sandbox.py) lets harness commands read the Python install the venv runs on,
and nothing else of the home folder that install sits in."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("ci_claude_sandbox", REPO_ROOT / "ci" / "claude-sandbox.py")
SANDBOX = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SANDBOX)


class PythonDirsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        # uv's layout: the venv names the minor-version link, which points at the patch-version install
        self.uv = self.root / "home" / ".local" / "share" / "uv" / "python"
        self.install = self.uv / "cpython-3.12.12-macos-aarch64-none"
        (self.install / "bin").mkdir(parents=True)
        self.link = self.uv / "cpython-3.12-macos-aarch64-none"
        self.link.symlink_to(self.install.name)
        (self.uv / "cpython-3.13.1-macos-aarch64-none").mkdir()  # another install, not the venv's
        self.harness = self.root / "harness"
        (self.harness / ".venv").mkdir(parents=True)

    def write_cfg(self, home: Path):
        (self.harness / ".venv" / "pyvenv.cfg").write_text(
            f"home = {home}\nimplementation = CPython\nuv = 0.9.0\nversion_info = 3.12.12\n")

    def test_uv_python_as_named_and_resolved(self):
        self.write_cfg(self.link / "bin")
        with mock.patch.object(SANDBOX, "HARNESS", self.harness):
            self.assertEqual(SANDBOX.python_dirs(), [str(self.link), str(self.install)])

    def test_no_link(self):
        self.write_cfg(self.install / "bin")
        with mock.patch.object(SANDBOX, "HARNESS", self.harness):
            self.assertEqual(SANDBOX.python_dirs(), [str(self.install)])

    def test_without_a_venv_the_running_python(self):
        with mock.patch.object(SANDBOX, "HARNESS", self.harness):
            dirs = SANDBOX.python_dirs()
        self.assertIn(os.path.realpath(os.sys.base_prefix), dirs)

    def test_in_the_settings_and_nothing_wider(self):
        self.write_cfg(self.link / "bin")
        with mock.patch.object(SANDBOX, "HARNESS", self.harness):
            fs = SANDBOX.settings("sim")["sandbox"]["filesystem"]
        # beside the temp folders (this test's own files are in one), only the venv's install: not uv's folder of them
        extra = [d for d in fs["allowRead"] if d not in SANDBOX.temp_dirs()]
        self.assertEqual(extra, [str(self.link), str(self.install)])
        self.assertNotIn(str(self.install), fs["allowWrite"])


if __name__ == "__main__":
    unittest.main()
