"""build_options (harness/buildoptions.py) and what ci/inputs.py makes of it in the job's first step."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import buildoptions as B

REPO_ROOT = Path(__file__).resolve().parents[1]


class Parse(unittest.TestCase):
    def test_nothing_given_is_all_defaults(self):
        for text in (None, "", "  ", "{}", '{"xcode": "", "pod_ref": null, "watch_model": "default"}'):
            self.assertEqual(B.parse(text, B.XCODES), {}, text)
        self.assertEqual(B.job_env({}), {
            "TH_XCODE_APP": "/Applications/Xcode_27.0.app", "TH_SIM_DEVICE": "iPhone 17", "TH_SIM_RUNTIME": "",
            "IN_WATCH_MODEL": "", "IN_FAKETANDEM_REF": "", "IN_POD_REF": ""})      # no TH_LIBRE3SIM_REF, TH_G7CGM_REF: the pinned ones

    def test_what_is_given(self):
        got = B.parse('{"xcode": 26.2, "sim_device": "iPad Pro 13-inch (M4)", "libre3sim_ref": "feat/x"}', B.XCODES)
        self.assertEqual(got, {"xcode": "26.2", "sim_device": "iPad Pro 13-inch (M4)", "libre3sim_ref": "feat/x"})
        env = B.job_env(got)
        self.assertEqual((env["TH_XCODE_APP"], env["TH_LIBRE3SIM_REF"]), ("/Applications/Xcode_26.2.app", "feat/x"))
        env = B.job_env(B.parse('{"g7sim_ref": "abc"}'))
        self.assertEqual((env["TH_G7CGM_REF"], "TH_LIBRE3SIM_REF" in env, "TH_G7SIM_REF" in env), ("abc", False, False))

    def test_mistakes_are_errors(self):
        for text, why in (("xcode=26.2", "not JSON"), ("[]", "an array"), ('"x"', "object"), ('{"xcod": "26.2"}', "unknown 'xcod'"),
                          ('{"xcode": "25.0"}', "the workers have"), ('{"xcode": 27}', "not a Xcode"),
                          ('{"watch_model": "43mm"}', "watch size"), ('{"pod_ref": "a b"}', "pod_ref"),
                          ('{"pod_ref": "a;b"}', "pod_ref"), ('{"sim_device": "x\\nTH_EVIL=1"}', "sim_device"),
                          ('{"sim_device": ["iPhone 17"]}', "sim_device"), ('{"sim_runtime": true}', "sim_runtime")):
            with self.assertRaisesRegex(B.BuildOptionsError, why, msg=text):
                B.parse(text, B.XCODES)

    def test_a_ref_needs_its_emulator(self):
        B.check_emulators({"pod_ref": "x"}, "pod-o5", "")
        B.check_emulators({"faketandem_ref": "x", "libre3sim_ref": "y"}, "faketandem", "libre3")
        B.check_emulators({"g7sim_ref": "x"}, "simulator", "g7")
        for options, pump, cgm in (({"g7sim_ref": "x"}, "", "libre3"), ({"g7sim_ref": "x"}, "pod-dash", ""),
                                   ({"pod_ref": "x"}, "", ""), ({"faketandem_ref": "x"}, "pod-dash", ""),
                                   ({"libre3sim_ref": "x"}, "simulator", "simulator")):
            with self.assertRaisesRegex(B.BuildOptionsError, "no use"):
                B.check_emulators(options, pump, cgm)


class FirstStep(unittest.TestCase):
    def run_step(self, options: str, **env):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "env"
            cp = subprocess.run([sys.executable, str(REPO_ROOT / "ci" / "inputs.py"), f"{d}/args"], cwd=d, text=True,
                                capture_output=True, env={"PATH": os.environ["PATH"], "GITHUB_ENV": str(out),
                                                          "IN_TRIO": "dev", "IN_BUILD_OPTIONS": options, **env})
            return cp, out.read_text() if out.exists() else ""

    def test_it_sets_the_later_steps_environment(self):
        cp, env = self.run_step('{"xcode": "26.2", "pod_ref": "x"}', IN_PUMP="pod-dash")
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertIn("TH_XCODE_APP=/Applications/Xcode_26.2.app\n", env)
        self.assertIn("IN_POD_REF=x\n", env)
        self.assertEqual(cp.stdout, "pr=\npr_owner=\n")      # it goes to $GITHUB_OUTPUT

    def test_a_mistake_ends_the_job_there(self):
        cp, env = self.run_step('{"nope": 1}')
        self.assertEqual((cp.returncode, env), (1, ""))
        self.assertIn("::error::build_options: unknown 'nope'", cp.stdout)


if __name__ == "__main__":
    unittest.main()
