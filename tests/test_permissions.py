import argparse
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import cli, permissions as PM, pipeline
from harness.util import HarnessError

BUNDLE = "org.example.trio"
GRANTED_STATUS = {"notifications": "authorized", "alert": "enabled", "sound": "enabled", "badge": "enabled",
                  "lock_screen": "enabled", "critical_alert": "notSupported", "alarmkit": "authorized", "errors": []}


def parse(*argv):
    return cli.build_parser().parse_args(cli.hoist_global_options(list(argv)))


class FakeSim:
    """A simulator with one app's data container in a temporary directory; launch records the shim's env."""

    def __init__(self, root: Path, installed=True):
        self.root, self.installed, self.launches = root, installed, []

    def is_installed(self, bundle_id):
        return self.installed

    def app_data_container(self, bundle_id):
        return self.root / "container"

    def launch(self, bundle_id, terminate_first=True):
        with mock.patch.object(PM, "shim_path", return_value=Path("/shim.dylib")):
            self.launches.append(PM.simulator_launch_env(self, bundle_id))


class FakeFlows:
    """settle() stands for the harness tapping Allow: after `taps` taps the shim reports `answer`."""

    def __init__(self, sim: FakeSim, answer: dict, taps: int = 1):
        self.sim, self.answer, self.taps, self.calls = sim, answer, taps, 0

    def settle(self, drv, run=None, *, rounds=4, labels=None):
        assert labels == PM.ALLOW_LABELS
        self.calls += 1
        if self.calls >= self.taps:
            (PM.container_dir(self.sim, BUNDLE) / "status.json").write_text(json.dumps(self.answer))
        return 1


class TempState(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patcher = mock.patch.object(PM, "STATE_FILE", self.tmp / "permissions.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        sleep = mock.patch.object(PM.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.sim = FakeSim(self.tmp)


class Options(unittest.TestCase):
    def test_parse_notifications(self):
        self.assertEqual(PM.parse_notifications(None), ["alert", "sound", "badge"])
        self.assertEqual(PM.parse_notifications("alert, criticalAlert"), ["alert", "criticalAlert"])
        self.assertEqual(PM.parse_notifications("none"), [])
        self.assertEqual(PM.parse_notifications(""), [])
        with self.assertRaises(HarnessError):
            PM.parse_notifications("alert,loud")

    def test_answered_and_granted(self):
        cfg = PM.config(["alert"], alarmkit=True)
        self.assertFalse(PM.answered(None, cfg))
        self.assertFalse(PM.answered({"notifications": "authorized", "alarmkit": "notDetermined"}, cfg))
        self.assertTrue(PM.answered({"notifications": "denied", "alarmkit": "denied"}, cfg))
        self.assertFalse(PM.granted({"notifications": "denied", "alarmkit": "authorized"}, cfg))
        self.assertTrue(PM.granted(GRANTED_STATUS, cfg))
        # below iOS 26 there is no AlarmKit to ask
        self.assertTrue(PM.granted({"notifications": "authorized", "alarmkit": "unavailable"}, cfg))
        # an app without NSAlarmKitUsageDescription cannot ask: nothing to wait for
        no_usage = {"notifications": "authorized", "alarmkit": "notDetermined",
                    "errors": ["alarmkit: the app has no NSAlarmKitUsageDescription; not asking"]}
        self.assertTrue(PM.answered(no_usage, cfg))
        self.assertTrue(PM.granted(no_usage, cfg))
        # what is not asked for does not count
        self.assertTrue(PM.granted({"notifications": "notDetermined", "alarmkit": "authorized"},
                                   PM.config([], alarmkit=True)))
        self.assertTrue(PM.granted({"notifications": "authorized", "alarmkit": "denied"},
                                   PM.config(["alert"], alarmkit=False)))

    def test_describe(self):
        self.assertIn("no answer", PM.describe(None))
        text = PM.describe(GRANTED_STATUS)
        self.assertIn("notifications authorized", text)
        self.assertIn("alarmkit authorized", text)
        self.assertIn("lock screen enabled", text)
        self.assertNotIn("alert", PM.describe({"notifications": "notDetermined", "alarmkit": "notDetermined"})
                         .replace("alarmkit", ""))


class ArmAndLaunch(TempState):
    def test_arm_writes_config_and_launch_env(self):
        d = PM.arm(self.sim, BUNDLE, PM.config(["alert"], True))
        self.assertEqual(json.loads((d / "config.json").read_text()), {"notifications": ["alert"], "alarmkit": True})
        self.sim.launch(BUNDLE)
        self.assertEqual(self.sim.launches[-1], {"DYLD_INSERT_LIBRARIES": "/shim.dylib"})
        # another app gets nothing
        self.assertEqual(PM.simulator_launch_env(self.sim, "org.example.other"), {})
        PM.disarm(self.sim, BUNDLE)
        self.assertFalse((d / "config.json").exists())
        self.sim.launch(BUNDLE)
        self.assertEqual(self.sim.launches[-1], {})

    def test_arm_drops_old_status(self):
        d = PM.container_dir(self.sim, BUNDLE)
        d.mkdir(parents=True)
        (d / "status.json").write_text("{}")
        PM.arm(self.sim, BUNDLE, PM.config([], True))
        self.assertFalse((d / "status.json").exists())

    def test_arm_needs_the_app(self):
        self.sim.installed = False
        with self.assertRaises(HarnessError):
            PM.arm(self.sim, BUNDLE, PM.config([], True))

    def test_no_launch_env_without_config(self):
        PM.arm(self.sim, BUNDLE, PM.config([], True))
        (PM.container_dir(self.sim, BUNDLE) / "config.json").unlink()
        self.assertEqual(PM.simulator_launch_env(self.sim, BUNDLE), {})

    def test_status_mid_write(self):
        d = PM.container_dir(self.sim, BUNDLE)
        d.mkdir(parents=True)
        (d / "status.json").write_text('{"notif')
        self.assertIsNone(PM.status(self.sim, BUNDLE))


class Grant(TempState):
    def test_grant_launches_with_shim_then_without(self):
        flows = FakeFlows(self.sim, GRANTED_STATUS, taps=2)
        st = PM.grant(self.sim, BUNDLE, flows, notifications=["alert", "sound", "badge"], timeout=30)
        self.assertEqual(st["notifications"], "authorized")
        self.assertEqual(flows.calls, 2)
        self.assertEqual(self.sim.launches, [{"DYLD_INSERT_LIBRARIES": "/shim.dylib"}, {}])
        self.assertIsNone(PM.current())

    def test_grant_without_relaunch(self):
        PM.grant(self.sim, BUNDLE, FakeFlows(self.sim, GRANTED_STATUS), relaunch=False)
        self.assertEqual(len(self.sim.launches), 1)

    def test_grant_disarms_when_the_shim_never_answers(self):
        class Silent:
            def settle(self, *a, **k):
                return 0
        clock = iter(range(0, 1000, 10))
        with mock.patch.object(PM.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(HarnessError):
                PM.grant(self.sim, BUNDLE, Silent(), timeout=30)
        self.assertIsNone(PM.current())
        self.assertFalse((PM.container_dir(self.sim, BUNDLE) / "config.json").exists())


class Pipeline(unittest.TestCase):
    def args(self, **kw):
        base = {"target": "sim", "onboarding": "preseed", "permissions": "auto"}
        base.update(kw)
        return argparse.Namespace(**base)

    def test_auto_grants_when_trio_onboarding_is_preseeded(self):
        trio = mock.Mock(flows=mock.Mock(PROMPTS_AFTER_PRESEED=False))
        loop = mock.Mock(flows=mock.Mock(PROMPTS_AFTER_PRESEED=True))
        with mock.patch.object(pipeline, "_app", return_value=trio):
            self.assertTrue(pipeline.wants_permissions(self.args()))
            self.assertFalse(pipeline.wants_permissions(self.args(onboarding="walk")))
            self.assertTrue(pipeline.wants_permissions(self.args(onboarding="walk", permissions="grant")))
            self.assertFalse(pipeline.wants_permissions(self.args(permissions="skip")))
            self.assertFalse(pipeline.wants_permissions(self.args(target="rooted-vnc", permissions="grant")))
        with mock.patch.object(pipeline, "_app", return_value=loop):
            self.assertFalse(pipeline.wants_permissions(self.args()))
            self.assertTrue(pipeline.wants_permissions(self.args(permissions="grant")))


class Cli(unittest.TestCase):
    def test_parse(self):
        a = parse("permissions", "grant", "--notifications", "alert,criticalAlert", "--no-alarmkit", "--timeout", "20")
        self.assertEqual((a.sub, a.notifications, a.no_alarmkit, a.timeout), ("grant", "alert,criticalAlert", True, 20.0))
        self.assertIs(a.fn, cli.cmd_permissions)
        self.assertEqual(parse("permissions", "status", "--json").sub, "status")
        self.assertEqual(parse("permissions", "build").sub, "build")


if __name__ == "__main__":
    unittest.main()
