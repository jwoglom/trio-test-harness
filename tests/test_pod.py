"""The pod emulator's side of the harness (harness/pod.py, podcli.py, flows/omnipod.py), with no pod, Go, Xcode or
simulator: a stand-in pod (HTTP), a stand-in pod binary for the supervisor, and a scripted screen for the setup flow."""
import contextlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from harness import build as B
from harness import pod as P
from harness import podcli as C
from harness.config import REPO_ROOT
from harness.driver import UINode
from harness.flows import omnipod as OP
from harness.sim import merge_launch_env
from harness.util import HarnessError
from tests.support import th

STATUS = {"id": "1F0A2B3C", "mode": "dash", "podType": "Omnipod DASH", "controller": "", "signedRejected": 0,
          "paired": True, "connected": False, "progress": 8, "progressName": "Running, above 50 U", "reservoir": 150.0,
          "delivered": 3.1, "minutesActive": 135, "alerts": 0, "fault": 0, "faultMinutes": 0, "basalActive": True,
          "tempBasalActive": False, "tempBasalEnd": "0001-01-01T00:00:00Z", "bolusActive": False, "bolusRemaining": 0,
          "extendedBolusActive": False, "crashNext": ""}


class FakePod:
    """Answers GET /status and POST /command as pod's control panel API does, and records the commands."""

    def __init__(self, status=None):
        self.status = dict(status or STATUS)
        self.commands: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, text):
                data = text.encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send(200, json.dumps(outer.status)) if self.path == "/status" else self._send(404, "not found")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.commands.append(body)
                if body.get("command") == "nope":
                    return self._send(400, 'unknown command "nope"')
                if body.get("command") == "changeReservoir":
                    outer.status["reservoir"] = body["value"]
                self._send(200, json.dumps(outer.status))

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@contextlib.contextmanager
def patched_pod(fake: FakePod, **record):
    state = {"api": fake.url, "mode": "dash", "pid": os.getpid(), **record}
    with mock.patch("harness.pod.current", return_value=state), mock.patch("harness.pod.record", return_value=state), \
            mock.patch("harness.pod.log_lines", return_value=[]), mock.patch("harness.daemon.is_running", return_value=False):
        yield


class Builders(unittest.TestCase):
    def test_age(self):
        self.assertEqual([C.parse_age(t) for t in ("71h30m", "79h", "3d", "2d23h", "71.5h", "4300m", "90")],
                         [4290, 4740, 4320, 4260, 4290, 4300, 90])
        for bad in ("soon", "71x", "101h", "-1", "h"):
            with self.assertRaises(HarnessError, msg=bad):
                C.parse_age(bad)

    def test_alerts(self):
        self.assertEqual(C.alerts_mask(["low-reservoir", "expiration-reminder"]), 0x18)
        self.assertEqual(C.alerts_mask(["Low_Reservoir"]), 0x10)
        self.assertEqual(C.alerts_mask(["4", "7"]), 0x90)
        self.assertEqual(C.alerts_mask(["clear"]), 0)
        self.assertEqual(C.alerts_mask([], mask=0x41), 0x41)
        self.assertEqual(P.alert_names(0x18), ["expiration-reminder", "low-reservoir"])
        for slots, mask in (([], None), (["nope"], None), (["low-reservoir"], 4), ([], 256)):
            with self.assertRaises(HarnessError):
                C.alerts_mask(slots, mask)

    def test_fault(self):
        self.assertEqual([C.fault_code(t) for t in ("occlusion", "0x14", "20", "empty-reservoir", "expired", "reset", "clear")],
                         [0x14, 0x14, 20, 0x18, 0x1C, 0x34, 0])
        for bad in ("boom", "0x1FF", "999"):
            with self.assertRaises(HarnessError, msg=bad):
                C.fault_code(bad)
        self.assertEqual(P.fault_text(0x14), "0x14 (occlusion)")
        self.assertEqual(P.fault_text(0x31), "0x31")

    def test_command_bodies(self):
        self.assertEqual(C.command_body("changeReservoir", 45), {"command": "changeReservoir", "value": 45})
        self.assertEqual(C.command_body("crashNextCommand", beforeProcessing=False),
                         {"command": "crashNextCommand", "beforeProcessing": False})
        with self.assertRaises(HarnessError):
            C.command_body("selfDestruct")
        body, what = C.typed_command(Namespace(sub="hangup", count=2, after_answering=True))
        self.assertEqual(body, {"command": "hangUpOnNextMessages", "value": 2, "afterAnswering": True})
        self.assertIn("after answering", what)
        body, _ = C.typed_command(Namespace(sub="hangup", count=1, after_answering=False))
        self.assertEqual(body, {"command": "hangUpOnNextMessages", "value": 1})
        body, _ = C.typed_command(Namespace(sub="fail-connects", count=3, hang_up_after=None))
        self.assertEqual(body, {"command": "failNextConnects", "value": 3})
        body, _ = C.typed_command(Namespace(sub="fail-connects", count=3, hang_up_after=2.5))
        self.assertEqual(body["hangUpAfter"], 2.5)
        with self.assertRaises(HarnessError):
            C.typed_command(Namespace(sub="reservoir", units=250))
        self.assertEqual(C.parse_extra(["beforeProcessing=true", "note=x"]), {"beforeProcessing": True, "note": "x"})

    def test_log_filter(self):
        lines = ["[th pod] 10:00:00 start 1: a new pod", "\x1b[36mINFO\x1b[0m[t] pkg pod; got command", "INFO[t] pkg pod; LTK ab",
                 "[th pod] 10:01:00 the pod exited with status 1; starting it again",
                 "[th pod] 10:01:01 start 2: the same pod, from its state"]
        self.assertEqual(C.filter_log(lines, grep="GOT COMMAND"), ["INFO[t] pkg pod; got command"])
        self.assertEqual(len(C.filter_log(lines, supervisor=True)), 3)
        self.assertEqual(C.filter_log(lines, last=1), [lines[-1]])
        self.assertEqual(P.restarts(lines), (1, 1))


class Summary(unittest.TestCase):
    def test_running_pod(self):
        lines = P.summary(STATUS)
        self.assertIn("Omnipod DASH 1F0A2B3C: paired; not connected; Running, above 50 U", lines[0])
        self.assertIn("reservoir 150.00 U, delivered 3.10 U; active 2 h 15 min", lines[1])
        self.assertEqual(lines[2], "delivery: basal running")
        self.assertEqual(lines[3], "alerts: none")

    def test_unpaired_faulted_and_o5(self):
        s = {**STATUS, "paired": False, "progress": 0, "progressName": "Initial", "basalActive": False}
        self.assertIn("not paired yet", P.summary(s)[0])
        s = {**STATUS, "fault": 0x14, "faultMinutes": 140, "alerts": 0x10, "bolusActive": True, "bolusRemaining": 1.25,
             "tempBasalActive": True, "tempBasalEnd": "2026-01-01T01:00:00Z", "crashNext": "after", "signedRejected": 2,
             "controller": "002A1C6C", "podType": "Omnipod 5"}
        text = "\n".join(P.summary(s))
        for want in ("FAULT 0x14 (occlusion) at minute 140", "bolus in progress, 1.25 U to go", "temp basal until 2026-01-01T01:00:00",
                     "low-reservoir (mask 0x10)", "crash after processing", "signed commands rejected: 2",
                     "paired with controller 002A1C6C"):
            self.assertIn(want, text)


class Cli(unittest.TestCase):
    def setUp(self):
        self.pod = FakePod()
        self.addCleanup(self.pod.close)

    def test_status_and_field(self):
        with patched_pod(self.pod):
            rc, out, _ = th("pod", "status")
            self.assertEqual(rc, 0)
            self.assertIn("Running, above 50 U", out)
            self.assertEqual(th("pod", "status", "--field", "progress")[1].strip(), "8")
            self.assertEqual(th("pod", "status", "--field", "paired")[1].strip(), "true")
            self.assertEqual(json.loads(th("pod", "status", "--json")[1])["id"], "1F0A2B3C")
            self.assertEqual(th("pod", "api", "GET", "/status", "--field", "podType")[1].strip(), "Omnipod DASH")

    def test_typed_commands_post_one_command_each(self):
        with patched_pod(self.pod):
            for argv, body in ((["reservoir", "8"], {"command": "changeReservoir", "value": 8.0}),
                               (["age", "71h30m"], {"command": "setActiveTime", "value": 4290}),
                               (["alerts", "low-reservoir"], {"command": "setAlerts", "value": 16}),
                               (["alerts", "clear"], {"command": "setAlerts", "value": 0}),
                               (["fault", "occlusion"], {"command": "setFault", "value": 20}),
                               (["fault", "clear"], {"command": "setFault", "value": 0}),
                               (["crash", "after"], {"command": "crashNextCommand", "beforeProcessing": False}),
                               (["ignore", "2"], {"command": "ignoreNextMessages", "value": 2}),
                               (["hangup", "1"], {"command": "hangUpOnNextMessages", "value": 1}),
                               (["fail-connects", "3", "--hang-up-after", "2"],
                                {"command": "failNextConnects", "value": 3, "hangUpAfter": 2.0}),
                               (["command", "setFault", "--value", "49"], {"command": "setFault", "value": 49.0})):
                self.pod.commands.clear()
                rc, out, err = th("pod", *argv)
                self.assertEqual((rc, self.pod.commands), (0, [body]), (argv, err))
            self.assertIn("reservoir 8.00 U", th("pod", "reservoir", "8")[1])

    def test_errors_are_reported(self):
        with patched_pod(self.pod):
            rc, _, err = th("pod", "api", "POST", "/command", '{"command": "nope"}')
            self.assertEqual(rc, 2)
            self.assertIn('unknown command "nope"', err)
            self.assertEqual(th("pod", "api", "POST", "/command", "{not json")[0], 2)
            self.assertEqual(th("pod", "fault", "boom")[0], 2)
        with mock.patch("harness.pod.current", return_value=None), mock.patch("harness.pod.record", return_value=None), \
                mock.patch("harness.daemon.is_running", return_value=False):
            rc, _, err = th("pod", "status")
            self.assertEqual(rc, 2)
            self.assertIn("no pod is running", err)

    def test_a_job_agent_may_not_start_or_stop_the_pod(self):
        with mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"}), mock.patch("harness.pod.start") as start, \
                mock.patch("harness.pod.stop") as stop:
            self.assertEqual(th("pod", "start")[0], 2)
            self.assertEqual(th("pod", "stop")[0], 2)
            start.assert_not_called()
            stop.assert_not_called()

    def test_new_goes_through_the_daemon_when_one_runs(self):
        calls = []

        class Remote:
            def __init__(self, target, timeout=None):
                pass

            def _call(self, method, *args):
                calls.append((method, args))
                return {"mode": "o5"} if method == "pod_new" else STATUS

        with mock.patch("harness.daemon.is_running", return_value=True), mock.patch("harness.daemon.RemoteDriver", Remote):
            rc, out, _ = th("pod", "new", "--mode", "o5")
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0], ("pod_new", ("o5",)))
        self.assertIn("a new Omnipod 5 pod", out)


FAKE_POD_BIN = textwrap.dedent("""\
    #!{python}
    # A stand-in pod: serves GET /status on its -api address, or follows a plan of exits (one line per start).
    import json, os, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    args = sys.argv[1:]
    opt = lambda name: args[args.index(name) + 1]
    plan_file = os.environ.get("FAKE_POD_PLAN")
    with open(os.environ["FAKE_POD_STARTS"], "a") as fh:
        fh.write(("fresh" if "-fresh" in args else "kept") + "\\n")
    if plan_file:
        plan = open(plan_file).read().split()
        step = plan.pop(0) if plan else "stay"
        open(plan_file, "w").write(" ".join(plan))
        if step == "paired":
            open(opt("-state"), "w").write("ck = []\\nltk = [1, 2, 3]\\n")
            sys.exit(1)
        if step == "unpaired":
            open(opt("-state"), "w").write("ck = []\\nltk = []\\n")
            sys.exit(1)
        if step == "deactivated":
            sys.exit(0)
        while step == "stay":
            time.sleep(0.2)
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            data = json.dumps({{"mode": opt("-mode"), "paired": False, "progress": 0}}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
    host, port = opt("-api").split(":")
    print("fake pod on", opt("-socket"), flush=True)
    HTTPServer((host, int(port)), H).serve_forever()
    """)


class Process(unittest.TestCase):
    """start / stop / the supervisor, around a stand-in pod binary."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "pod"
        self.bin.write_text(FAKE_POD_BIN.format(python=sys.executable))
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)
        self.starts = self.tmp / "starts"
        self.starts.write_text("")
        self.env = mock.patch.dict(os.environ, {"FAKE_POD_STARTS": str(self.starts)})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ("STATE_FILE", "LOG_FILE", "POD_STATE_FILE"):
            p = mock.patch.object(P, name, self.tmp / name.lower())
            p.start()
            self.addCleanup(p.stop)
        for target, value in (("harness.pod.binary", (self.bin, {"source": "stub", "sha": "abc"})),
                              ("harness.pod.socket_path", str(self.tmp / "pod.sock")),
                              ("harness.daemon.is_running", False)):
            p = mock.patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(P.stop)

    def test_start_status_stop(self):
        state = P.start(mode="o5", library=False)
        self.assertEqual((state["mode"], state["sha"], state["dylib"]), ("o5", "abc", ""))
        self.assertEqual(P.current()["pid"], state["pid"])
        self.assertEqual(P.status()["mode"], "o5")
        self.assertEqual(P.launch_env(), {})
        self.assertEqual(self.starts.read_text().split(), ["fresh"])
        run_dir = self.tmp / "run"
        self.assertTrue(P.stop(save_to=run_dir))
        self.assertEqual(sorted(p.name for p in (run_dir / "pod").iterdir()), ["pod.log", "status.json"])
        self.assertIn("[th pod]", (run_dir / "pod" / "pod.log").read_text())
        self.assertIsNone(P.record())
        self.assertFalse(P.stop())

    def test_the_library_is_injected_while_the_record_stands(self):
        lib = self.tmp / "libImpossiBLE.dylib"
        lib.write_text("")
        with mock.patch("harness.pod.impossible_dylib", return_value=lib):
            P.start(mode="dash")
        self.assertEqual(P.launch_env(), {"DYLD_INSERT_LIBRARIES": str(lib)})
        P.stop()
        self.assertEqual(P.launch_env(), {})

    def test_a_start_that_cannot_go_ahead_leaves_the_running_pod(self):
        first = P.start(mode="dash", library=False)
        with self.assertRaises(HarnessError):
            P.start(mode="dash", fresh=False, library=False)       # nothing paired to bring back
        with self.assertRaises(HarnessError):
            P.start(mode="eros", library=False)
        self.assertEqual(P.current()["pid"], first["pid"])

    def test_new_pod_reuses_binary_and_port(self):
        first = P.start(mode="dash", library=False)
        with mock.patch("harness.pod.binary", side_effect=AssertionError("built again")):
            second = P.new_pod("o5")
        self.assertEqual((second["api"], second["mode"], second["binary"]), (first["api"], "o5", first["binary"]))
        self.assertNotEqual(second["pid"], first["pid"])
        self.assertEqual(self.starts.read_text().split(), ["fresh", "fresh"])

    def test_another_provider_on_the_socket_is_refused(self):
        with mock.patch("harness.pod._socket_served", return_value=True):
            with self.assertRaises(HarnessError) as cm:
                P.start(mode="dash", library=False)
        self.assertIn("another ImpossiBLE provider", str(cm.exception))

    def _supervise(self, plan: str, fresh: bool = True, wait: float = 12.0) -> list[str]:
        plan_file = self.tmp / "plan"
        plan_file.write_text(plan)
        steps = len(plan.split())
        proc = subprocess.Popen([sys.executable, "-m", "harness.pod", str(P.POD_STATE_FILE), "1" if fresh else "0",
                                 str(self.bin), "-state", str(P.POD_STATE_FILE)], cwd=str(REPO_ROOT),
                                env={**os.environ, "FAKE_POD_PLAN": str(plan_file)},
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + wait
        while time.time() < deadline and len(self.starts.read_text().split()) < steps and proc.poll() is None:
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        self.out = proc.communicate(timeout=10)[0]
        self.rc = proc.returncode
        return self.starts.read_text().split()

    def test_supervisor_restarts_a_paired_pod_with_its_state(self):
        self.assertEqual(self._supervise("paired stay"), ["fresh", "kept"])
        self.assertIn("the same pod, from its state", self.out)
        self.assertEqual(self.rc, 0)

    def test_supervisor_replaces_a_pod_that_was_never_paired(self):
        # an unpaired pod's state file would bring back a pod that believes it is paired
        self.assertEqual(self._supervise("unpaired stay"), ["fresh", "fresh"])
        self.assertIn("the last one had not been paired", self.out)

    def test_supervisor_gives_a_deactivated_pod_a_successor(self):
        self.assertEqual(self._supervise("paired deactivated stay"), ["fresh", "kept", "fresh"])
        self.assertIn("the pod was deactivated; a new pod takes its place", self.out)

    def test_supervisor_gives_up_on_a_pod_that_will_not_stay_up(self):
        starts = self._supervise("unpaired " * P.MAX_QUICK_EXITS + "stay", wait=20)
        self.assertEqual(len(starts), P.MAX_QUICK_EXITS)
        self.assertEqual(self.rc, 1)
        self.assertIn("giving up", self.out)

    def test_paired_reads_the_long_term_key(self):
        P.POD_STATE_FILE.write_text("ck = []\nltk = []\nmode = \"dash\"\n")
        self.assertFalse(P.paired(P.POD_STATE_FILE))
        P.POD_STATE_FILE.write_text("ck = [1]\nltk = [171, 205, 3]\n")
        self.assertTrue(P.paired(P.POD_STATE_FILE))
        self.assertFalse(P.paired(self.tmp / "missing"))


class Source(unittest.TestCase):
    def setUp(self):
        self.src = Path(tempfile.mkdtemp())
        self.kit = self.src / "OmnipodKit" / "OmnipodKit"
        (self.kit / "PumpManager").mkdir(parents=True)
        self.o5 = patch = mock.patch("harness.pod.o5_data", return_value="import Foundation\n@_cdecl(\"O5RegistrationDataInstall\")\n")
        patch.start()
        self.addCleanup(patch.stop)

    def test_omnipodkit_support(self):
        self.assertIsNone(P.supports_impossible(Path(tempfile.mkdtemp())))
        swift = self.kit / "PumpManager" / "OmniPumpManager.swift"
        swift.write_text("var mocksPod: Bool { return true }")
        self.assertFalse(P.supports_impossible(self.src))
        with self.assertRaises(HarnessError) as cm:
            P.check_source(self.src, "Loop")
        self.assertIn("--submodule OmnipodKit@next-dev", str(cm.exception))
        swift.write_text('return state.podType.isEros || NSClassFromString("CBSPeripheral") == nil')
        self.assertTrue(P.supports_impossible(self.src))
        P.check_source(self.src)

    def test_registration_data_is_in_the_checkout_only_for_the_build(self):
        dest = P.o5_data_path(self.src)
        with P.o5_registration(self.src) as path:
            self.assertEqual(path, dest)
            text = dest.read_text()
            self.assertTrue(text.startswith(P.O5_MARKER))
            self.assertIn("O5RegistrationDataInstall", text)
        self.assertFalse(dest.exists())
        with self.assertRaises(RuntimeError):
            with P.o5_registration(self.src):
                raise RuntimeError("xcodebuild failed")
        self.assertFalse(dest.exists())

    def test_the_checkouts_own_file_is_used_and_kept(self):
        dest = P.o5_data_path(self.src)
        dest.write_text("// mine\n")
        with P.o5_registration(self.src):
            self.assertEqual(dest.read_text(), "// mine\n")
        self.assertEqual(dest.read_text(), "// mine\n")
        self.assertFalse(P.remove_stale_o5_data(self.src))
        self.assertTrue(dest.exists())

    def test_a_leftover_from_an_interrupted_build_is_removed(self):
        dest = P.o5_data_path(self.src)
        dest.write_text(P.O5_MARKER + "\nleft behind\n")
        self.assertTrue(P.remove_stale_o5_data(self.src))
        self.assertFalse(dest.exists())

    def test_no_omnipodkit_no_registration_data(self):
        with self.assertRaises(HarnessError):
            with P.o5_registration(Path(tempfile.mkdtemp())):
                pass

    def test_build_wraps_xcodebuild(self):
        dest = P.o5_data_path(self.src)
        seen = {}

        def fake_build(src, target, **kw):
            seen.update(present=dest.exists(), **kw)
            return "built"

        with mock.patch.object(B, "_build", side_effect=fake_build):
            self.assertEqual(B.build(self.src, "sim", o5_data=True, configuration="Debug"), "built")
            self.assertEqual((seen["present"], seen["features"], seen["configuration"]), (True, (B.POD_O5,), "Debug"))
            self.assertFalse(dest.exists())
            with self.assertRaises(HarnessError):
                B.build(self.src, "device", o5_data=True)
            dest.write_text(P.O5_MARKER + "\nleft behind\n")
            seen.clear()
            B.build(self.src, "device", trollstore=True)
            self.assertEqual(seen, {"present": False, "trollstore": True})

    def test_build_info_remembers_the_feature(self):
        bi = B.BuildInfo(target="sim", configuration="Debug", source_dir="/s", app_path="/a.app", bundle_id="b", ipa_path=None,
                         features=[B.POD_O5])
        self.assertTrue(bi.pod_o5)
        self.assertFalse(B.BuildInfo(**{k: v for k, v in bi.__dict__.items() if k != "features"}).pod_o5)

    def test_impossible_pin_follows_g7sims_script(self):
        script = "set -eu\n\n# Library 3.1.0\nrepo=https://github.com/mickeyl/ImpossiBLE\ncommit=58fe38d\n\nhere=$(pwd)\n"
        self.assertEqual(P.impossible_pin(script), ("https://github.com/mickeyl/ImpossiBLE", "58fe38d"))
        self.assertEqual(P.impossible_pin("echo nothing here"), P.IMPOSSIBLE_PIN)


class LaunchEnv(unittest.TestCase):
    def test_injected_libraries_are_joined(self):
        self.assertEqual(merge_launch_env({"TANDEMKIT_VIRTUAL_PUMP": "h:1"}, {"DYLD_INSERT_LIBRARIES": "/a.dylib"},
                                          {"DYLD_INSERT_LIBRARIES": "/b.dylib"}),
                         {"TANDEMKIT_VIRTUAL_PUMP": "h:1", "DYLD_INSERT_LIBRARIES": "/a.dylib:/b.dylib"})
        self.assertEqual(merge_launch_env({"DYLD_INSERT_LIBRARIES": "/a.dylib"}, {"DYLD_INSERT_LIBRARIES": "/a.dylib"}, {}),
                         {"DYLD_INSERT_LIBRARIES": "/a.dylib"})
        self.assertEqual(merge_launch_env({}, {}), {})


class Pipeline(unittest.TestCase):
    def test_pump_names(self):
        from harness import pipeline
        self.assertEqual([P.mode_of(p) for p in pipeline.PUMPS], [None, None, "dash", "o5"])

    def test_options_are_checked_before_anything_runs(self):
        from harness import pipeline
        for argv, want in ((["--pump", "pod-dash", "--mode", "rooted-vnc"], "needs --mode simulator"),
                           (["--pump", "pod-o5", "--mode", "simulator", "--pump-scenario", "recent-doses"], "--pump-scenario is for"),
                           (["--mode", "simulator", "--pump-setup", "walk"], "--pump-setup is for"),
                           (["--mode", "simulator", "--pod-ref", "x"], "--pod-ref is for")):
            with mock.patch.object(pipeline, "run_stages", side_effect=AssertionError("ran")):
                with self.assertRaises(HarnessError, msg=argv) as cm:
                    pipeline.main(["--yes", "--in-place", "/nowhere", *argv])
            self.assertIn(want, str(cm.exception))

    def test_what_the_smoke_stage_sets_up(self):
        from harness import pipeline
        args = Namespace(pump="pod-dash", pump_setup="preseed", no_smoke=False, no_cgm_sim=False, no_pump_sim=False)
        self.assertTrue(pipeline.pairs_pod(args))
        self.assertEqual(pipeline.smoke_devices(args), ["Glucose Simulator"])
        self.assertFalse(pipeline.pairs_pod(Namespace(**{**vars(args), "pump_setup": "walk"})))
        self.assertFalse(pipeline.pairs_pod(Namespace(**{**vars(args), "no_smoke": True})))
        self.assertFalse(pipeline.pairs_pod(Namespace(**{**vars(args), "pump": "faketandem"})))
        sim = Namespace(**{**vars(args), "pump": "simulator"})
        self.assertEqual(pipeline.smoke_devices(sim), ["Glucose Simulator", "Pump Simulator"])

    def test_the_workflow_offers_the_same_pumps(self):
        from harness import pipeline
        text = (REPO_ROOT / ".github" / "workflows" / "e2e.yml").read_text()
        m = re.search(r"^      pump:\n(?:.*\n)*?        options: \[([^\]]+)\]", text, re.M)
        self.assertEqual([o.strip() for o in m.group(1).split(",")], pipeline.PUMPS)
        inputs = text.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertLessEqual(len(re.findall(r"^      \w+:\s*$", inputs, re.M)), 25, "workflow_dispatch takes 25 inputs")


class AgentNotes(unittest.TestCase):
    def _notes(self, pump):
        d = Path(tempfile.mkdtemp())
        (d / "run.json").write_text(json.dumps({"pump": pump}))
        return P.agent_notes(d)

    def test_notes_follow_the_run(self):
        walk = self._notes({"kind": "pod", "mode": "dash", "paired": False})
        self.assertIn("an Omnipod DASH pod emulated by pod", walk)
        self.assertIn("has not been paired yet", walk)
        self.assertNotIn("{pod_type}", walk)
        self.assertNotIn("### Omnipod 5", walk)
        paired = self._notes({"kind": "pod", "mode": "o5", "paired": True})
        self.assertIn("paired, primed and started the pod", paired)
        self.assertIn("### Omnipod 5", paired)
        self.assertIn("choose **Omnipod 5**", paired)
        self.assertEqual(self._notes({"kind": "faketandem"}), "")
        self.assertEqual(P.agent_notes(Path(tempfile.mkdtemp())), "")


def node(label, identifier="", x=100, y=2000, w=900, h=120):
    return UINode(label=label, value="", identifier=identifier, role="Button", enabled=True, x=x, y=y, w=w, h=h)


class Screen:
    """A driver over a scripted screen: a list of nodes, and what a tap or drag on them leads to."""

    def __init__(self, nodes=None):
        self.nodes = list(nodes or [])
        self.actions: list[tuple] = []
        self.on_action = None

    def find(self, text, *, exact=False, role=None):
        return [n for n in self.nodes if n.matches(text, exact=exact)]

    def screen_size(self):
        return 1179, 2556

    def _did(self, kind, *args):
        self.actions.append((kind, *args))
        if self.on_action:
            self.on_action(kind, *args)

    def tap(self, x, y, **kw):
        self._did("tap", x, y)

    def tap_text(self, text, *, exact=False, index=0, ocr_fallback=True, screenshot_for_ocr=None):
        hits = self.find(text, exact=exact)
        if not hits:
            raise LookupError(text)
        self._did("tap_text", text)
        return hits[0].center

    def drag(self, x1, y1, x2, y2, **kw):
        self._did("drag", x1, y1, x2, y2)

    def swipe(self, x1, y1, x2, y2, **kw):
        self._did("swipe", x1, y1, x2, y2)


class SetupStep(unittest.TestCase):
    def test_action_button_states(self):
        for label, want in (("Pair pod.", "Pair pod."), ("Pairing.", "wait"), ("Priming. Please wait.", "wait"),
                            ("Pod paired successfully. Continue.", "Pod paired successfully. Continue."),
                            ("Continue", "Continue"), ("Inserting. Please wait.", "wait"), ("Checking Insertion", "wait"),
                            ("Cannula inserted successfully. Continue.", "Cannula inserted successfully. Continue.")):
            drv = Screen([node("Pair Pod", y=150, h=80), node(label, OP.ACTION)])
            self.assertEqual(OP.setup_step(drv, "dash"), want, label)
            self.assertEqual(len(drv.actions), 0 if want == "wait" else 1, label)

    def test_slide_button_is_dragged_along_its_track(self):
        drv = Screen([node(OP.SLIDE, OP.ACTION, x=300, y=2200, w=500, h=60)])
        self.assertEqual(OP.setup_step(drv, "dash"), OP.SLIDE)
        kind, x1, y1, x2, y2 = drv.actions[0]
        self.assertEqual((kind, y1, y2), ("drag", 2230, 2230))
        self.assertLess(x1, 200)
        self.assertGreater(x2, 1050)
        self.assertEqual(OP.setup_step(drv, "dash", slides=1), OP.SLIDE)
        self.assertEqual(drv.actions[1][0], "swipe")

    def test_a_failed_step_is_an_error_with_its_text(self):
        drv = Screen([node("No pods found. Make sure your pod is filled and nearby.", OP.ACTION), node("Deactivate Pod")])
        with self.assertRaises(HarnessError) as cm:
            OP.setup_step(drv, "dash")
        self.assertIn("No pods found", str(cm.exception))

    def test_pod_type_is_chosen_before_it_is_confirmed(self):
        drv = Screen([node("Omnipod Classic", y=600), node("Omnipod DASH", y=800), node("Omnipod 5", y=1000),
                      node(OP.CONFIRM_TYPE, y=2300)])
        self.assertEqual(OP.setup_step(drv, "o5"), "Omnipod 5, Confirm Pod Type")
        self.assertEqual([a[:2] for a in drv.actions], [("tap_text", "Omnipod 5"), ("tap", 550)])

    def test_plain_screens(self):
        self.assertEqual(OP.setup_step(Screen([node("Next")]), "dash"), "Next")
        self.assertEqual(OP.setup_step(Screen([node("Continue", y=2300), node("Confirm", y=1400), node("Cancel", y=1500)]), "dash"), "Confirm")
        self.assertEqual(OP.setup_step(Screen([node("Yes"), node("No")]), "dash"), "Yes")
        self.assertEqual(OP.setup_step(Screen([node(OP.FINISH)]), "dash"), "finish")
        self.assertEqual(OP.setup_step(Screen([node("Main")]), "dash"), "")

    def test_an_omnipod_5_without_registration_data_says_so(self):
        drv = Screen([node("Tap ‘Continue’ to download a certificate to be stored in order to pair with Omnipod 5 Pods."),
                      node("Continue")])
        with self.assertRaises(HarnessError) as cm:
            OP.setup_step(drv, "o5")
        self.assertIn("--pump pod-o5", str(cm.exception))


class AddPod(unittest.TestCase):
    """The whole walk over a scripted app: each action moves it to its next screen, and the pod follows."""

    SCREENS = [
        [node("Continue")],                                                       # Pod Setup
        [node("Next")],                                                           # Expiration Reminder
        [node("Next")],                                                           # Low Reservoir
        [node("Continue")],                                                       # Insulin Type
        [node("Omnipod DASH", y=800), node("Omnipod 5", y=1000), node(OP.CONFIRM_TYPE, y=2300)],
        [node("Ready to pair with an Omnipod 5 Pod.", y=600), node("Continue")],  # Omnipod 5 Setup
        [node("Pair pod.", OP.ACTION)],
        [node("Priming. Please wait.", OP.ACTION)],                               # moves on by itself
        [node("Pod paired successfully. Continue.", OP.ACTION)],
        [node("Continue", OP.ACTION)],                                            # Attach Pod
        [node("Continue", OP.ACTION), node("Confirm", y=1400)],                   # its alert
        [node(OP.SLIDE, OP.ACTION)],
        [node("Inserting. Please wait.", OP.ACTION)],
        [node("Cannula inserted successfully. Continue.", OP.ACTION)],
        [node("Yes"), node("No")],
        [node(OP.FINISH)],
        [node("Main")],
    ]

    def _walk(self, mode, screens):
        drv = Screen(screens[0])
        at = {"i": 0, "looks": 0}

        def advance(kind, *args):
            if kind == "tap_text":
                return                           # choosing a row leaves the screen where it is
            at["i"] = min(at["i"] + 1, len(screens) - 1)
            drv.nodes = list(screens[at["i"]])

        drv.on_action = advance
        real_find = drv.find

        def find(text, **kw):
            # a screen that is waiting moves on after it has been looked at a few times
            if screens[at["i"]] and (screens[at["i"]][0].label in OP.WAITING):
                at["looks"] += 1
                if at["looks"] >= 4:
                    at["looks"] = 0
                    advance("time")
            return real_find(text, **kw)

        drv.find = find
        F = mock.Mock()
        F.OMNIPOD_ROWS = ("devicePickerItem-Omni", "Omnipod")
        F.open_pump_picker.side_effect = lambda d, r, via_settings=False: setattr(drv, "nodes", [node("Omnipod", "devicePickerItem-Omni")])
        picked = drv.tap_text

        def tap_text(text, **kw):
            out = picked(text, **kw)
            if text == "devicePickerItem-Omni":
                drv.nodes = list(screens[0])
            return out

        drv.tap_text = tap_text
        running = {**STATUS, "mode": mode}
        with mock.patch("harness.pod.status", side_effect=lambda: {**STATUS, "paired": False, "progress": 0}
                        if at["i"] < len(screens) - 1 else running), \
                mock.patch("harness.pod.wait_until_running", return_value=running), mock.patch("time.sleep"):
            status = OP.add_pod(drv, None, F, mode, timeout=600)
        return drv, F, status

    def test_dash(self):
        screens = [s for s in self.SCREENS if not any("Ready to pair" in n.label for n in s)]
        drv, F, status = self._walk("dash", screens)
        self.assertEqual(status["progress"], 8)
        kinds = [a[0] for a in drv.actions]
        self.assertEqual(kinds.count("drag"), 1)
        self.assertIn(("tap_text", "Omnipod DASH"), drv.actions)
        F.open_pump_picker.assert_called_once()
        F.reset_to_home.assert_called_once()
        self.assertEqual(drv.nodes[0].label, "Main")

    def test_omnipod_5_goes_through_its_extra_screen(self):
        drv, _, status = self._walk("o5", self.SCREENS)
        self.assertIn(("tap_text", "Omnipod 5"), drv.actions)
        self.assertEqual(status["mode"], "o5")

    def test_an_already_paired_pod_is_not_set_up_again(self):
        with mock.patch("harness.pod.status", return_value=STATUS):
            with self.assertRaises(HarnessError) as cm:
                OP.add_pod(Screen(), None, mock.Mock(), "dash")
        self.assertIn("already paired", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
