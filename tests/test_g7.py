"""The Dexcom G7 emulator's side of the harness (harness/g7.py, g7cli.py, cgmsim.py, flows/trio.py's pairing), with no
g7sim, Go, Xcode or simulator: a stand-in g7sim (a real process) and a scripted screen."""
import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from harness import cgmsim as S
from harness import g7 as G
from harness import libre3 as L
from harness import pipeline
from harness import pod as P
from harness import webui
from harness.flows import trio as T
from harness.util import HarnessError
from tests.support import th
from tests.test_libre3 import Screens

ACTIVATION = "2026-01-01T00:00:00.123456789Z"

# A stand-in g7sim: the API routes the harness uses, and /new re-executing itself under the same pid.
FAKE_BIN = textwrap.dedent("""\
    #!{python}
    import json, os, sys, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    args = sys.argv[1:]
    opt = lambda name, d=None: args[args.index(name) + 1] if name in args else d
    print("12:00:00.000000 start", " ".join(args), flush=True)
    if os.environ.get("FAKE_G7_DIES"):
        sys.exit("cannot serve")
    new = json.loads(os.environ.get("FAKE_G7_NEW") or "{{}}")
    n = int(os.environ.get("FAKE_G7_N", "0"))
    st = {{"serial": new.get("serial", 1111 if new else int(opt("-serial", 0))),
          "code": new.get("code", "9876" if new else opt("-code")), "slots": {{}}, "bondMode": "off", "stopped": False,
          "activation": f"2026-01-01T00:00:0{{n}}Z", "lifetimeHours": 240, "warmupMinutes": 27, "window": {{}},
          "latest": {{"glucose": 120, "state": 6}},
          "glucoseMode": {{"kind": "sine", "value": 120, "amplitude": 50, "periodMinutes": 240}}}}
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def send(self, code, body):
            data = body.encode()
            self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
        def do_GET(self): self.send(200, json.dumps(st))
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
            print("12:00:01.000000 POST", self.path, json.dumps(body), flush=True)
            if self.path == "/pair":      # not g7sim's: what the app's pairing leaves
                st["slots"] = {{"2": {{"lastSeen": "2026-01-01T03:00:00Z", "held": True, "misses": 0, "bonded": True}}}}
            if self.path == "/new":
                self.send(200, '{{"name": "DXCM11"}}')
                os.environ.update(FAKE_G7_N=str(n + 1), FAKE_G7_NEW=json.dumps(body))
                threading.Timer(0.2, lambda: os.execv(sys.executable, [sys.executable, sys.argv[0], *args])).start()
                return
            if self.path == "/glucose":
                st["glucoseMode"] = body
            if self.path == "/stop":
                st["stopped"] = body["stopped"]
            self.send(200, json.dumps(st))
    class S(HTTPServer):
        allow_reuse_address = True
    host, port = opt("-api").split(":")
    S((host, int(port)), H).serve_forever()
    """)


class Process(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin, self.lib = self.tmp / "g7sim", self.tmp / "lib.dylib"
        self.bin.write_text(FAKE_BIN.format(python=sys.executable))
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)
        self.lib.write_bytes(b"..IMPOSSIBLE_SOCKET..")
        patches = [mock.patch.object(G, n, self.tmp / n.lower()) for n in ("STATE_FILE", "LOG_FILE", "SENSOR_STATE_FILE")]
        patches += [mock.patch.object(P, "STATE_FILE", self.tmp / "pod.json"),
                    mock.patch.object(L, "STATE_FILE", self.tmp / "libre3.json"),
                    mock.patch("harness.g7.prepare", side_effect=lambda library=True: {
                        "binary": str(self.bin), "sha": "abc", **({"dylib": str(self.lib)} if library else {})}),
                    mock.patch("harness.g7.socket_path", return_value=str(self.tmp / "s.sock")),
                    mock.patch("harness.daemon.is_running", return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(G.stop)

    def posts(self):
        return [l.split("POST ", 1)[1] for l in G.log_lines() if "POST " in l]

    def test_start_launch_env_stop(self):
        state = G.start(age=60)
        self.assertEqual(G.launch_env(), {"DYLD_INSERT_LIBRARIES": str(self.lib),
                                          "IMPOSSIBLE_SOCKET": str(self.tmp / "s.sock")})
        self.assertTrue(state["api"].startswith("http://127.0.0.1:"))
        # what the app's scan answers with in the Simulator
        self.assertIn("-fresh -code 4321 -serial 7810293746 -model g7 -days 10 -age 60m", G.log_lines()[0])
        self.assertTrue(G.scannable(G.status()))
        self.assertTrue(G.stop(save_to=self.tmp / "run"))
        self.assertEqual([p.name for p in sorted((self.tmp / "run" / "g7").iterdir())], ["g7sim.log", "status.json"])
        self.assertEqual((G.launch_env(), G.record(), G.stop()), ({}, None, False))

    def test_new_is_one_a_scan_finds_until_the_app_has_paired_one(self):
        first = G.start()
        self.assertTrue(G.scannable(G.new_sensor(age=0)))
        self.assertEqual(G.current(), first)            # the same process, socket and address: the app needs no relaunch
        G.api("POST", "/pair")
        second = G.new_sensor(model="stelo", warmup=5)
        self.assertEqual((G.scannable(second), second["code"]), (False, "9876"))
        self.assertEqual([p for p in self.posts() if p.startswith("/new")], [
            '/new {"model": "g7", "days": 10, "ageMinutes": 0, "code": "4321", "serial": 7810293746}',
            '/new {"model": "stelo", "days": 15, "ageMinutes": 180, "warmupMinutes": 5}'])

    def test_new_replaces_one_that_died(self):
        first = G.start()
        P._kill(first["pid"])
        with self.assertRaisesRegex(HarnessError, "g7 new"):
            G.status()
        G.new_sensor()
        self.assertNotEqual(G.current()["pid"], first["pid"])

    def test_one_that_will_not_stay_up_says_why(self):
        with mock.patch.dict(os.environ, {"FAKE_G7_DIES": "1"}), self.assertRaisesRegex(HarnessError, "cannot serve"):
            G.start()
        self.assertIsNone(G.record())

    def test_one_provider_at_a_time(self):
        for path, want in ((P.STATE_FILE, "pod stop"), (L.STATE_FILE, "libre3 stop")):
            path.write_text('{"pid": 1}')
            with self.assertRaisesRegex(HarnessError, want):
                G.start()
            path.unlink()
        G.start()
        with mock.patch("harness.pod.binary", return_value=(self.bin, {})), self.assertRaisesRegex(HarnessError, "g7 stop"):
            P.start(library=False)
        with self.assertRaisesRegex(HarnessError, "g7 stop"):
            L.start(reuse={"binary": str(self.bin)}, library=False)
        self.assertTrue(G.current())        # each refusal left it running

    def test_out_of_range_ends_by_itself_or_when_told(self):
        G.start()
        status = G.out_of_range(0.02)
        self.assertTrue(status["stopped"])
        self.assertIn("off the air (out of range) until 20", "\n".join(G.summary(status)))
        deadline = time.time() + 15
        while G.status()["stopped"] and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(G.status()["stopped"])
        G.out_of_range(30)
        helper = G.record()["back_pid"]
        self.assertFalse(G.out_of_range(0)["stopped"])
        from harness.faketandem import _alive
        self.assertFalse(_alive(helper))
        self.assertNotIn("back_at", G.record())

    def test_stopping_ends_the_wait_too(self):
        G.start()
        G.out_of_range(30)
        helper = G.record()["back_pid"]
        G.stop()
        from harness.faketandem import _alive
        self.assertFalse(_alive(helper))

    def test_commands(self):
        G.start()
        for argv in (("glucose", "180"), ("glucose", "150", "--mode", "sine", "--period", "60"), ("state", "warmup"),
                     ("terminate",), ("state", "ok"), ("forget",), ("bond", "sensor-loses"), ("bond", "refuse")):
            self.assertEqual(th("g7", *argv)[0], 0, argv)
        sine = '"kind": "sine", "value": 150.0, "amplitude": 40, "periodMinutes": 60.0'
        self.assertEqual(self.posts(), [
            '/glucose {"kind": "fixed", "value": 180.0}', "/glucose {" + sine + "}",
            "/glucose {" + sine + ', "algorithmState": 2}', "/glucose {" + sine + ', "algorithmState": 25}',
            "/glucose {" + sine + "}", "/forget null", '/bond {"sensorLosesBond": 2}', '/bond {"mode": "refuse"}'])
        out = th("g7", "status")[1]
        self.assertIn("its code is 4321", out)
        self.assertNotIn("7810293746", out)
        self.assertEqual(th("g7", "status", "--field", "latest.glucose")[1].strip(), "120")
        self.assertEqual(th("g7", "log", "--grep", "POST /glucose", "--count")[1].strip(), "5")
        for bad in (("glucose", "20"), ("out-of-range", "-1"), ("new", "--warmup", "20h")):
            self.assertEqual(th("g7", *bad)[0], 2, bad)


class Readings(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        for name in ("SENSOR_STATE_FILE", "LOG_FILE"):
            p = mock.patch.object(G, name, tmp / name)
            p.start()
            self.addCleanup(p.stop)
        G.SENSOR_STATE_FILE.write_text(json.dumps({"activation": ACTIVATION, "readings": [
            {"index": i, "time": i * 300, "state": 2 if i == 0 else 6, **({"glucose": 100 + i} if i else {})}
            for i in range(5)]}))

    def test_how_the_app_got_each(self):
        def message(index):      # sensor time, index, two bytes, age, glucose, state
            return "4e00" + (index * 300 + 3).to_bytes(4, "little").hex() + index.to_bytes(2, "little").hex() + "0000" \
                   + "0300" + (100 + index).to_bytes(2, "little").hex() + "06"
        G.LOG_FILE.write_text("\n".join([
            f"12:00:00 AA control -> {message(4)}", "12:00:01 restarting as the new sensor",
            f"12:05:00 AA control -> {message(1)}", "12:20:01 AA: backfilled 2 readings (600..900)"]))
        rows = G.readings()
        self.assertEqual([r["app"] for r in rows], ["", "live", "backfill", "backfill", ""])
        self.assertEqual(rows[1], {"index": 1, "time": "2026-01-01T00:05:00Z", "glucose": 101, "state": "ok", "app": "live"})
        self.assertEqual((rows[0]["glucose"], rows[0]["state"]), (None, "warmup"))
        self.assertEqual(len(G.log_lines()), 2)              # the messages' bytes only when asked for
        self.assertEqual(len(G.log_lines(raw=True)), 4)

    def test_no_sensor_has_none(self):
        G.SENSOR_STATE_FILE.unlink()
        self.assertEqual(G.readings(), [])


class Status(unittest.TestCase):
    NOW = datetime(2026, 1, 1, 3, 1, tzinfo=timezone.utc)

    def status(self, **slot):
        return {"activation": ACTIVATION, "code": "1234", "serial": 1, "lifetimeHours": 240, "warmupMinutes": 27,
                "slots": {"2": slot} if slot else {}, "glucoseMode": {"kind": "fixed", "value": 120}, "latest": {}}

    def test_paired_is_what_the_sensor_says_of_a_collected_reading(self):
        self.assertFalse(G.paired(self.status()))
        self.assertFalse(G.paired(self.status(lastSeen="0001-01-01T00:00:00Z", bonded=True)))
        self.assertFalse(G.paired(self.status(lastSeen="2026-01-01T03:00:00Z", bonded=False)))
        self.assertTrue(G.paired(self.status(lastSeen="2026-01-01T03:00:00.5-05:00", bonded=True)))

    def test_the_summary(self):
        text = "\n".join(G.summary(self.status(lastSeen="2026-01-01T03:00:00Z", bonded=True, misses=2), self.NOW))
        self.assertIn("collected the reading of 03:00:00Z and missed 2 since", text)
        self.assertIn("inserted 0 d 3 h 0 min ago, for 10 days\n", text)
        self.assertIn("type it", G.summary(self.status(), self.NOW)[0])
        late = lambda **kw: "\n".join(G.summary(self.status(), self.NOW + timedelta(**kw)))
        self.assertIn("grace period", late(days=10))
        self.assertIn("session is over", late(days=11))


class Cli(unittest.TestCase):
    def test_a_job_agent_may_not_start_or_stop_it(self):
        with mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"}), mock.patch("harness.g7.start") as start, \
                mock.patch("harness.g7.stop") as stop:
            self.assertEqual((th("g7", "start")[0], th("g7", "stop")[0]), (2, 2))
            start.assert_not_called()
            stop.assert_not_called()

    def test_requests_go_through_the_daemon_when_one_runs(self):
        calls = []

        class Remote:
            def __init__(self, target, timeout=None):
                pass

            def _call(self, method, *args):
                calls.append((method, args))
                return {"slots": {}}

        with mock.patch("harness.daemon.is_running", return_value=True), mock.patch("harness.daemon.RemoteDriver", Remote):
            G.status()
            G.new_sensor(0)
            G.out_of_range(12)
        self.assertEqual(calls, [("g7_api", ("GET", "/status", None)), ("g7_new", (0, None, None, "g7")), ("g7_range", (12,))])
        from harness import daemon
        self.assertEqual(daemon.G7_CALLS, {"g7_api", "g7_new", "g7_range"})


class Setup(unittest.TestCase):
    def test_the_library_gets_the_socket_patch_unless_it_has_one(self):
        """A pod's and a Libre 3's library stay what they were; g7sim's patches do not name the socket yet."""
        self.assertIn("IMPOSSIBLE_SOCKET", G.SOCKET_PATCH.read_text())
        tree, out = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        (tree / "simulator" / "impossible-patches").mkdir(parents=True)
        (tree / "simulator" / "impossible-patches" / "0001.patch").write_text("x")
        applied = []

        def names(patch):
            with mock.patch("harness.pod._checkout", side_effect=RuntimeError), mock.patch("harness.pod.hashlib") as h, \
                    self.assertRaises(Exception):
                h.sha256.side_effect = lambda data: applied.append(data) or (_ for _ in ()).throw(RuntimeError())
                P.build_impossible(tree, "g7sim", out, socket_patch=patch)
            return applied.pop()

        plain = names(None)
        self.assertEqual(names(G.SOCKET_PATCH), plain + G.SOCKET_PATCH.read_bytes())
        (tree / "simulator" / "impossible-patches" / "0002.patch").write_text("+ getenv(\"IMPOSSIBLE_SOCKET\")")
        self.assertEqual(names(G.SOCKET_PATCH), names(None))

    def test_the_sensors_g7sim_is_pinned_and_apart_from_a_pods(self):
        from harness.config import DEFAULTS
        self.assertRegex(DEFAULTS["TH_G7CGM_REF"], r"^[0-9a-f]{40}$")
        self.assertEqual(DEFAULTS["TH_G7SIM_REF"], "main")

    def test_the_source_must_have_a_g7sensorkit_that_pairs_here(self):
        src = Path(tempfile.mkdtemp())
        with self.assertRaisesRegex(HarnessError, "no G7SensorKit submodule"):
            G.check_source(src, "Trio")
        swift = src / G.SUPPORT_SOURCE
        swift.parent.mkdir(parents=True)
        swift.write_text("simulated pairing")
        with self.assertRaisesRegex(HarnessError, "stand-in"):
            G.check_source(src, "Trio")
        swift.write_text('NSClassFromString("ImpossiBLE.CBSPeripheral")')
        G.check_source(src, "Trio")

    def test_where_it_is_refused(self):
        for argv, want in ((["--mode", "rooted-vnc"], "--cgm g7 needs --mode simulator"),
                           (["--mode", "simulator", "--app", "loop"], "--cgm g7 is for Trio"),
                           (["--mode", "simulator", "--pump", "pod-dash"], "--cgm g7 cannot be combined")):
            with mock.patch.dict(os.environ), mock.patch.object(pipeline, "run_stages", side_effect=AssertionError("ran")), \
                    self.assertRaises(HarnessError, msg=argv) as cm:
                pipeline.main(["--yes", "--in-place", "/nowhere", "--cgm", "g7", *argv])
            self.assertIn(want, str(cm.exception))

    def test_what_the_smoke_stage_sets_up(self):
        args = Namespace(cgm="g7", pump="simulator", pump_setup="preseed", no_smoke=False, no_cgm_sim=False, no_pump_sim=False)
        self.assertEqual(pipeline.smoke_devices(args), ["Dexcom G7 (g7sim)", "Pump Simulator"])

    def test_the_pipelines_choices_are_the_modules(self):
        self.assertEqual(pipeline.CGMS, ["simulator", *S.KINDS])
        for kind in S.KINDS:
            self.assertEqual(S.module(kind).KIND, kind)
            self.assertTrue(hasattr(T, f"add_{kind}"))
        self.assertIsNone(S.module("simulator"))

    def test_the_web_ui_takes_it_where_it_runs(self):
        form = {"app": "trio", "target": "simulator", "trio": "dev", "cgm": "g7"}
        self.assertEqual(webui.Manager.validate(form)["cgm"], "g7")
        self.assertEqual(webui._sims({"cgm": "g7", "cgm_sim": True, "pump_sim": True}), ["Dexcom G7", "Pump Simulator"])
        for other in ({"app": "loop"}, {"target": "rooted-vnc"}, {"pump": "pod-o5"}):
            with self.assertRaisesRegex(ValueError, "cgm: g7"):
                webui.Manager.validate({**form, **other})

    def test_agent_notes_follow_the_run(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(S.agent_notes(d), "")
        for paired, notes, note in ((True, "has paired the sensor", "Dexcom G7 on g7sim (paired and connected"),
                                    (False, "has **not** been paired", "you pair it in the app")):
            (d / "run.json").write_text(json.dumps({"cgm": {"kind": "g7", "paired": paired}}))
            self.assertIn(notes, S.agent_notes(d))
            self.assertIn("every 5 minutes", S.agent_notes(d))
            self.assertNotIn("{state}", S.agent_notes(d))
            self.assertIn(note, S.smoke_note(d))


class Stack(Screens):
    """The app as WebDriverAgent shows it: the screens gone through stay in the tree, behind the one in front."""

    def __init__(self, *screens):
        super().__init__(*(sum(screens[:n + 1], []) for n in range(len(screens) - 1)), screens[-1])

    def type_text(self, text):
        self.tap_text(f"typed {text}")


class Pairing(unittest.TestCase):
    START = (["Dexcom G7", "Use with the Dexcom App Instead", "Pair Sensor"],
             ["New Sensor", "Apply the Sensor", "How to Apply a Sensor", "Sensor Is On, Continue"],
             ["Scan the Applicator", "Scan Applicator", "Enter Code by Hand"])
    END = (["Sensor Paired", "Continue"], ["Dexcom Share", "Sign In", "Not Now"], ["Main"])

    def pair(self, drv, code=None):
        clock = iter(range(0, 100000, 2))
        with mock.patch.object(T, "step"), mock.patch.object(time, "sleep"), \
                mock.patch.object(time, "time", side_effect=lambda: 1e6 + next(clock)):
            T.pair_g7(drv, None, code)

    def test_g7sensorkits_screens(self):
        drv = Stack(*self.START, *self.END)
        self.pair(drv)
        self.assertEqual(drv.taps, ["Pair Sensor", "Sensor Is On, Continue", "Scan Applicator", "Continue", "Not Now"])

    def test_a_code_typed_by_hand(self):
        drv = Stack(*self.START, ["Enter the 4-digit pairing code printed on the sensor applicator.", "Continue"], *self.END)
        self.pair(drv, code="9876")
        self.assertEqual(drv.taps[2:], ["Enter Code by Hand", "typed 9876", "Continue", "Not Now"])

    def test_nothing_is_tapped_while_it_pairs(self):
        drv = Stack(*self.START, ["Searching for sensor", "If iOS asks to pair with the sensor, tap Pair.", "Cancel"], ["x"])
        with self.assertRaisesRegex(HarnessError, "did not finish"):
            self.pair(drv)
        self.assertEqual(len(drv.taps), 3)

    def test_a_replacements_setup_ends_with_done(self):
        drv = Stack(["Sensor Paired", "Done"], ["Main"])
        self.pair(drv)
        self.assertEqual(drv.taps, ["Done"])

    def test_a_failed_pairing_reports_what_the_screen_says(self):
        drv = Stack(*self.START, ["The sensor did not accept that code. Check it.", "Try Again", "Change Code"], ["x"])
        with self.assertRaisesRegex(HarnessError, "did not accept that code"):
            self.pair(drv)

    def add(self, pair, wait=None, screen=("Try Again",)):
        status = {"slots": {}, "code": "1234", "serial": 1, "glucoseMode": {}}
        drv = Screens(list(screen), ["Searching"])
        with mock.patch.object(T, "_open_cgm_picker"), mock.patch.object(T, "_tap_picker_row") as row, \
                mock.patch.object(T, "pair_g7", side_effect=pair) as pair_g7, mock.patch.object(T, "step"), \
                mock.patch.object(T, "reset_to_home", return_value=True), mock.patch.object(time, "sleep"), \
                mock.patch.object(G, "status", return_value=status), \
                mock.patch.object(G, "wait_until_connected", return_value=wait):
            try:
                return T.add_g7(drv), drv, pair_g7
            finally:
                row.assert_called_once_with(drv, "devicePickerItem-G7CGMManager")

    def test_a_failed_pairing_is_tried_again_where_it_stopped(self):
        got, drv, pair = self.add([HarnessError("no"), None], wait={"ok": 1})
        self.assertEqual((got, drv.taps, pair.call_count), ({"ok": 1}, ["Try Again"], 2))
        self.assertEqual(pair.call_args.args[2], "1234")       # not the scan's sensor: its code is typed

    def test_the_sensor_is_the_judge(self):
        with self.assertRaisesRegex(HarnessError, "collected no reading"):
            self.add([None])


if __name__ == "__main__":
    unittest.main()
