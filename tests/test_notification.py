import unittest
from unittest import mock

from harness import cli
from harness.sim import SimulatorDriver
from harness.util import HarnessError


class FakeWDA:
    def __init__(self, hits, fronts):
        self.hits, self.fronts, self.taps = hits, list(fronts), []

    def find_elements(self, text, exact=False):
        return self.hits

    def tap(self, x, y):
        self.taps.append((x, y))

    def click_element(self, eid):
        self.taps.append(eid)

    def active_bundle(self):
        return self.fronts.pop(0) if len(self.fronts) > 1 else self.fronts[0]


def driver(wda):
    drv = object.__new__(SimulatorDriver)
    drv.open_notification_center = mock.Mock()
    drv.ensure_wda = mock.Mock(return_value=wda)
    return drv


def el(label, x, y, w, h):
    return {"id": label, "label": label, "enabled": True, "rect": {"x": x, "y": y, "width": w, "height": h}}


@mock.patch("harness.sim.time.sleep", lambda s: None)
class TapNotification(unittest.TestCase):
    def test_taps_the_notification_not_its_title(self):
        wda = FakeWDA([el("Browser Build needs attention", 30, 210, 200, 20),
                       el("Trio, Browser Build needs attention, There may be an issue", 10, 200, 360, 90)],
                      [SimulatorDriver.SPRINGBOARD, "org.nightscout.TEST.trio"])
        result = driver(wda).tap_notification("Browser Build needs attention")
        self.assertEqual(wda.taps, ["Trio, Browser Build needs attention, There may be an issue"])
        self.assertEqual(result["front"], "org.nightscout.TEST.trio")
        self.assertTrue(result["opened"])

    def test_taps_again_while_springboard_stays_in_front(self):
        wda = FakeWDA([el("Browser Build needs attention", 10, 200, 360, 90)], [SimulatorDriver.SPRINGBOARD])
        result = driver(wda).tap_notification("Browser Build", timeout=0.03)
        self.assertFalse(result["opened"])
        self.assertEqual(len(wda.taps), 3)

    def test_falls_back_to_a_coordinate_tap(self):
        wda = FakeWDA([el("Browser Build needs attention", 10, 200, 360, 90)], ["org.nightscout.TEST.trio"])
        wda.click_element = mock.Mock(side_effect=HarnessError("not hittable"))
        self.assertTrue(driver(wda).tap_notification("Browser Build")["opened"])
        self.assertEqual(wda.taps, [(190, 245)])

    def test_no_such_notification(self):
        with self.assertRaises(HarnessError):
            driver(FakeWDA([], [SimulatorDriver.SPRINGBOARD])).tap_notification("Nothing here")


class Parser(unittest.TestCase):
    def test_notification_tap_args(self):
        a = cli.build_parser().parse_args(["notification", "tap", "Browser Build", "--timeout", "5"])
        self.assertEqual((a.fn, a.sub, a.text, a.timeout), (cli.cmd_notification, "tap", "Browser Build", 5.0))
