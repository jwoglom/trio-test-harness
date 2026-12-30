"""The Libre 3 emulator's side of the harness (harness/libre3.py, libre3cli.py, flows/trio.py's pairing), with no
libre3sim, Go, Xcode or simulator: a stand-in libre3sim (a real process) and a scripted screen."""
import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from harness import cgmsim as S
from harness import g7 as G
from harness import libre3 as L
from harness import libre3cli as C
from harness import pipeline
from harness import pod as P
from harness import webui
from harness.driver import UINode
from harness.flows import trio as T
from harness.util import HarnessError
from tests.support import th

# A stand-in libre3sim: the API routes the harness uses, and /new re-executing itself under the same pid.
FAKE_BIN = textwrap.dedent("""\
    #!{python}
    import json, os, sys, threading, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    args = sys.argv[1:]
    opt = lambda name, d=None: args[args.index(name) + 1] if name in args else d
    print("12:00:00 start", " ".join(a for a in args if a.startswith("-")), flush=True)
    print("12:00:00 NFC a8 0102 -> a5000badcafe", flush=True)
    if os.environ.get("FAKE_LIBRE3_DIES"):
        sys.exit("cannot serve")
    n = int(os.environ.get("FAKE_LIBRE3_N", "0"))
    st = {{"serial": f"3SENSOR{{n}}", "pin": "c0ffee00", "hasAuthKey": False, "connected": False, "advertising": True,
          "wearMinutes": 20160, "warmupMinutes": 60, "lifeCount": 180, "activated": "x", "glucose": 120,
          "glucoseMode": {{"kind": "sine", "value": 120, "amplitude": 40, "periodMinutes": 240}}}}
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def send(self, code, body):
            data = body.encode()
            self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        def do_GET(self): self.send(200, json.dumps(st))
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
            print("12:00:01 POST", self.path, json.dumps(body), flush=True)
            if self.path == "/disconnect" and not st["connected"]:
                return self.send(409, "no phone is connected")
            if self.path == "/new":
                self.send(200, '{{"status": "restarting"}}')
                os.environ["FAKE_LIBRE3_N"] = str(n + 1)
                threading.Timer(0.2, lambda: os.execv(sys.executable, [sys.executable, sys.argv[0], *args])).start()
                return
            if self.path == "/glucose":
                st["glucoseMode"] = body
            if self.path == "/terminate":
                st["terminated"] = body
            self.send(200, json.dumps(st))
    class S(HTTPServer):
        allow_reuse_address = True
    host, port = opt("-api").split(":")
    S((host, int(port)), H).serve_forever()
    """)


class Process(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin, self.lib = self.tmp / "libre3sim", self.tmp / "lib.dylib"
        self.bin.write_text(FAKE_BIN.format(python=sys.executable))
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)
        self.lib.write_bytes(b"..IMPOSSIBLE_SOCKET..")
        patches = [mock.patch.object(L, n, self.tmp / n.lower()) for n in
                   ("STATE_FILE", "LOG_FILE", "SENSOR_STATE_FILE", "KEYS_FILE")]
        patches += [mock.patch.object(P, "STATE_FILE", self.tmp / "pod.json"),
                    mock.patch.object(G, "STATE_FILE", self.tmp / "g7.json"),
                    mock.patch("harness.libre3.prepare", side_effect=lambda library=True: {
                        "binary": str(self.bin), "sha": "abc", **({"dylib": str(self.lib)} if library else {})}),
                    mock.patch("harness.libre3.socket_path", return_value=str(self.tmp / "s.sock")),
                    mock.patch("harness.daemon.is_running", return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(L.stop)

    def posts(self):
        return [l.split("POST ", 1)[1] for l in L.log_lines() if "POST " in l]

    def test_start_launch_env_stop(self):
        state = L.start()
        self.assertEqual(L.launch_env(), {"DYLD_INSERT_LIBRARIES": str(self.lib), "LIBRE3SIM_URL": state["api"],
                                          "IMPOSSIBLE_SOCKET": str(self.tmp / "s.sock")})
        self.assertTrue(state["api"].startswith("http://127.0.0.1:"))
        self.assertIn("-fresh", L.log_lines()[0])
        self.assertTrue(L.stop(save_to=self.tmp / "run"))
        self.assertEqual((L.launch_env(), L.record(), L.stop()), ({}, None, False))

    def test_what_a_run_keeps_has_no_pin_or_keys(self):
        L.start()
        L.stop(save_to=self.tmp / "run")
        saved = sorted((self.tmp / "run" / "libre3").iterdir())
        self.assertEqual([p.name for p in saved], ["libre3sim.log", "status.json"])
        text = "".join(p.read_text() for p in saved)
        self.assertNotIn("c0ffee00", text)
        self.assertNotIn("badcafe", text)
        self.assertIn("NFC a8 answered", text)

    def test_without_the_library_nothing_is_injected(self):
        L.start(library=False)
        self.assertEqual(L.launch_env(), {})

    def test_new_keeps_the_process_and_the_address(self):
        first = L.start()
        self.assertEqual(L.new_sensor(age=0)["serial"], "3SENSOR1")
        self.assertEqual(L.current(), first)
        self.assertEqual(self.posts(), ['/new {"wearDays": 14, "warmupMinutes": 60, "ageMinutes": 0}'])

    def test_new_replaces_one_that_died(self):
        first = L.start()
        P._kill(first["pid"])
        with self.assertRaisesRegex(HarnessError, "libre3 new"):
            L.status()
        L.new_sensor()
        self.assertNotEqual(L.current()["pid"], first["pid"])

    def test_one_that_will_not_stay_up_says_why(self):
        with mock.patch.dict(os.environ, {"FAKE_LIBRE3_DIES": "1"}), self.assertRaisesRegex(HarnessError, "cannot serve"):
            L.start()
        self.assertIsNone(L.record())

    def test_one_provider_at_a_time(self):
        P.STATE_FILE.write_text('{"pid": 1}')
        with self.assertRaisesRegex(HarnessError, "pod stop"):
            L.start()
        P.STATE_FILE.unlink()
        L.start()
        with mock.patch("harness.pod.binary", return_value=(self.bin, {})), \
                self.assertRaisesRegex(HarnessError, "libre3 stop"):
            P.start(library=False)
        with mock.patch("harness.pod._socket_served", return_value=True), \
                self.assertRaisesRegex(HarnessError, "another ImpossiBLE provider"):
            L.start()

    def test_commands(self):
        L.start()
        self.assertEqual(th("libre3", "glucose", "180")[0], 0)
        self.assertEqual(th("libre3", "glucose", "150", "--mode", "sine", "--period", "60")[0], 0)
        self.assertEqual(th("libre3", "out-of-range", "10")[0], 0)
        self.assertEqual(th("libre3", "terminate", "--reason", "replace")[0], 0)
        self.assertEqual(self.posts(), [
            '/glucose {"kind": "fixed", "value": 180.0}',
            '/glucose {"kind": "sine", "value": 150.0, "amplitude": 40, "periodMinutes": 60.0}',
            '/out-of-range {"minutes": 10.0}', '/terminate {"errorData": 8}'])
        rc, out, _ = th("libre3", "status")
        self.assertIn("ENDED EARLY with error 8", out)
        self.assertNotIn("3SENSOR", out)
        self.assertEqual(th("libre3", "status", "--field", "glucose")[1].strip(), "120")
        self.assertNotIn("c0ffee00", th("libre3", "status", "--json")[1])
        rc, _, err = th("libre3", "disconnect")
        self.assertEqual(rc, 2)
        self.assertIn("no phone is connected", err)
        self.assertEqual(th("libre3", "log", "--grep", "POST /glucose", "--count")[1].strip(), "2")
        self.assertEqual(th("libre3", "glucose", "20")[0], 2)


class Cli(unittest.TestCase):
    def test_a_job_agent_may_not_start_or_stop_it(self):
        with mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"}), mock.patch("harness.libre3.start") as start, \
                mock.patch("harness.libre3.stop") as stop:
            self.assertEqual((th("libre3", "start")[0], th("libre3", "stop")[0]), (2, 2))
            start.assert_not_called()
            stop.assert_not_called()

    def test_requests_go_through_the_daemon_when_one_runs(self):
        calls = []

        class Remote:
            def __init__(self, target, timeout=None):
                pass

            def _call(self, method, *args):
                calls.append((method, args))
                return {"pin": "x", "connected": True}

        with mock.patch("harness.daemon.is_running", return_value=True), mock.patch("harness.daemon.RemoteDriver", Remote):
            self.assertEqual(L.status(), {"connected": True})
            L.new_sensor(0)
        self.assertEqual(calls, [("libre3_api", ("GET", "/status", None)), ("libre3_new", (0, 14, 60))])
        from harness import daemon
        self.assertEqual(daemon.LIBRE3_CALLS, {"libre3_api", "libre3_new"})

    def test_glucose_options(self):
        for bad in (dict(value=500), dict(value=100, amplitude=10), dict(value=100, mode="sine", period=0)):
            with self.assertRaises(HarnessError, msg=bad):
                C.glucose_body(**bad)


class Setup(unittest.TestCase):
    def test_the_socket_is_the_checkouts_unless_the_library_knows_one_path_only(self):
        lib = Path(tempfile.mkdtemp()) / "lib"
        lib.write_bytes(b"IMPOSSIBLE_SOCKET")
        with mock.patch("harness.daemon._socket_dir"):
            self.assertRegex(L.socket_path(str(lib)), r"/th-\w+/libre3\.sock$")
        lib.write_bytes(b"/tmp/impossible.sock")
        self.assertEqual(L.socket_path(str(lib)), P.DEFAULT_SOCKET)

    def test_the_source_must_have_a_libreloop_that_knows_libre3sim(self):
        src = Path(tempfile.mkdtemp())
        with self.assertRaisesRegex(HarnessError, "no LibreLoop submodule"):
            L.check_source(src, "Trio")
        swift = src / L.SUPPORT_SOURCE
        swift.parent.mkdir(parents=True)
        with self.assertRaisesRegex(HarnessError, "no libre3sim support"):
            L.check_source(src, "Trio")
        swift.write_text('environment["LIBRE3SIM_URL"]')
        L.check_source(src, "Trio")

    def test_where_it_is_refused(self):
        for argv, want in ((["--mode", "rooted-vnc"], "needs --mode simulator"),
                           (["--mode", "simulator", "--app", "loop"], "is for Trio"),
                           (["--mode", "simulator", "--pump", "pod-dash"], "cannot be combined")):
            with mock.patch.dict(os.environ), mock.patch.object(pipeline, "run_stages", side_effect=AssertionError("ran")), \
                    self.assertRaises(HarnessError, msg=argv) as cm:
                pipeline.main(["--yes", "--in-place", "/nowhere", "--cgm", "libre3", *argv])
            self.assertIn(want, str(cm.exception))

    def test_what_the_smoke_stage_sets_up(self):
        args = Namespace(cgm="libre3", pump="simulator", pump_setup="preseed", no_smoke=False, no_cgm_sim=False,
                         no_pump_sim=False)
        self.assertEqual(pipeline.smoke_devices(args), ["FreeStyle Libre 3 (libre3sim)", "Pump Simulator"])
        args.no_cgm_sim = True
        self.assertEqual(pipeline.smoke_devices(args), ["Pump Simulator"])
        self.assertIsNone(pipeline.emulated_cgm(Namespace()))       # a round saved before there was --cgm

    def test_the_web_ui_takes_it_where_it_runs(self):
        form = {"app": "trio", "target": "simulator", "trio": "dev", "cgm": "libre3"}
        self.assertEqual(webui.Manager.validate(form)["cgm"], "libre3")
        self.assertEqual(webui.Manager.validate({**form, "cgm": ""})["cgm"], "simulator")
        for other in ({"app": "loop"}, {"target": "rooted-vnc"}, {"pump": "pod-o5"}):
            with self.assertRaisesRegex(ValueError, "cgm: libre3"):
                webui.Manager.validate({**form, **other})

    def test_agent_notes_follow_the_run(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(S.agent_notes(d), "")
        (d / "run.json").write_text(json.dumps({"cgm": {"kind": "libre3", "paired": True}}))
        self.assertIn("has paired the sensor", S.agent_notes(d))
        self.assertIn("paired and connected", S.smoke_note(d))
        (d / "run.json").write_text(json.dumps({"cgm": {"kind": "libre3", "paired": False}}))
        self.assertIn("has **not** been paired", S.agent_notes(d))
        self.assertNotIn("{state}", S.agent_notes(d))


def node(label, identifier=""):
    return UINode(label=label, value="", identifier=identifier, role="Button", enabled=True, x=100, y=2000, w=900, h=120)


class Screens:
    """A driver over a sequence of screens; tapping a screen's last label shows the next one."""

    def __init__(self, *screens):
        self.screens, self.taps = [[node(l) for l in s] for s in screens], []

    def ui_tree(self):
        return self.screens[0]

    def find(self, text, *, exact=False, role=None):
        return [n for n in self.ui_tree() if n.matches(text, exact=exact)]

    def tap_text(self, text, **kw):
        self.taps.append(text)
        if len(self.screens) > 1:
            self.screens.pop(0)


class Pairing(unittest.TestCase):
    def pair(self, drv):
        with mock.patch.object(T, "_open_cgm_picker"), mock.patch.object(T, "_tap_picker_row") as row, \
                mock.patch.object(T, "step"), mock.patch.object(time, "sleep"):
            T._add_libre3_once(drv, None, False)
        row.assert_called_once_with(drv, "devicePickerItem-LibreLoopCGMManager")

    def test_libreloops_screens(self):
        drv = Screens(["Apply a new Sensor", "HOW TO APPLY A SENSOR", "Next"], ["Scan new Sensor", "Start pairing"],
                      ["Sensor 3ABCDEFGH paired", "Done"], ["Main"])
        self.pair(drv)
        self.assertEqual(drv.taps, ["Next", "Start pairing", "Done"])

    def test_a_failed_pairing_reports_what_the_screen_says(self):
        drv = Screens(["No activation response from the sensor. Try scanning again.", "Try again", "Cancel"])
        with self.assertRaisesRegex(HarnessError, "No activation response"):
            self.pair(drv)

    def test_the_sensor_is_the_judge(self):
        with mock.patch.object(T, "_add_device"), mock.patch.object(L, "status", return_value={"connected": False}), \
                mock.patch.object(L, "wait_until_connected", return_value=None), \
                self.assertRaisesRegex(HarnessError, "not connected"):
            T.add_libre3(None)


if __name__ == "__main__":
    unittest.main()
