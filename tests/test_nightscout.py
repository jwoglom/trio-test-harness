"""The Nightscout beside the simulator (harness/nightscout.py, nsproxy.py, nightscoutcli.py, flows/nightscout.py), with no
Node, MongoDB or simulator: the real supervisor, proxy and certificate around stand-in programs, and a scripted Trio."""
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from harness import nightscout as N
from harness import nightscoutcli as C
from harness import nsproxy as X
from harness import pipeline, webui
from harness.config import REPO_ROOT
from harness.driver import UINode
from harness.flows import nightscout as NF
from harness.util import HarnessError
from tests.support import th

# A program that opens the port it is told to, as mongod does.
MONGOD = """
import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1]))); s.listen(5)
time.sleep(600)
"""
# As much of Nightscout as the harness talks to: collections in memory, a readable API, an echoing WebSocket.
NODE = """
import hashlib, json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
secret = open(os.environ["API_SECRET_FILE"]).read()
print("env", sorted(k for k in os.environ if "TOKEN" in k), "secret", secret, "deviceToken: 'abcdef'", flush=True)
held = {}
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.headers.get("Upgrade"):
            self.close_connection = True
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\n\\r\\n")
            self.wfile.write(self.connection.recv(100).upper()); return
        name = self.path.split("?")[0].rsplit("/", 1)[-1].split(".")[0]
        self.reply(200, {"status": "ok"} if name == "status" else held.get(name, [])[::-1])
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("api-secret") != hashlib.sha1(secret.encode()).hexdigest():
            return self.reply(401, {"message": "Unauthorized"})
        docs = held.setdefault(self.path.rsplit("/", 1)[-1].split(".")[0], [])
        for d in body if isinstance(body, list) else [body]:
            if d not in docs: docs.append(d)      # an entry uploaded twice is one entry
        self.reply(200, body)
ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
"""
ENTRY = {"type": "sgv", "sgv": 120, "date": 1798571910000, "dateString": "2026-12-29T19:18:30Z", "direction": "Flat"}


def script(path: Path, text: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{textwrap.dedent(text)}")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Running(unittest.TestCase):
    """One started Nightscout for the class, all of it in a temporary directory."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.patches = [mock.patch.object(N, "STATE_FILE", cls.tmp / "nightscout.json"),
                       mock.patch.object(N, "LOG_FILE", cls.tmp / "nightscout.log"),
                       mock.patch.object(N, "WORK_DIR", cls.tmp / "work"),
                       mock.patch.object(N, "cache_dir", return_value=cls.tmp),
                       mock.patch.object(N, "node", return_value=(script(cls.tmp / "node", NODE), 22)),
                       mock.patch.dict(os.environ, {"TH_GIT_TOKEN": "a-token"}),
                       mock.patch("harness.daemon.is_running", return_value=False)]
        for p in cls.patches:
            p.start()
        (cls.tmp / "server").mkdir()
        cls.prepared = {"mongod": str(script(cls.tmp / "mongod", MONGOD)), "server": str(cls.tmp / "server"),
                        "version": "15.0.9", "source": "test"}
        try:
            cls.state = N.start(cls.prepared)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        N.stop()
        for p in cls.patches:
            p.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def tearDown(self):
        N.control({"clear": True})

    def conn(self, trust=True) -> http.client.HTTPSConnection:
        ctx = ssl.create_default_context(cafile=self.state["ca"] if trust else None)
        return http.client.HTTPSConnection("localhost", int(self.state["url"].rsplit(":", 1)[1]), context=ctx, timeout=10)

    def post(self, path: str, body, conn=None) -> int:
        c = conn or self.conn()
        c.request("POST", path, json.dumps(body),
                  {"api-secret": hashlib.sha1(N.api_secret().encode()).hexdigest(), "Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        return r.status


class Proxy(Running):
    def test_an_entry_sent_twice_is_one_entry_and_two_requests(self):
        since = time.time()
        for _ in range(2):
            self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 200)
        self.assertEqual(N.collection("entries").count(ENTRY), 1)
        rows = X.filter_rows(N.requests(), method="post", path="entries", since=since)
        self.assertEqual([(r["status"], r["items"], r["body"], r["secret"]) for r in rows], [(200, 1, [ENTRY], True)] * 2)

    def test_the_certificate_is_one_ios_takes(self):
        with contextlib.closing(self.conn()) as c:
            c.connect()
            cert = c.sock.getpeercert()
        self.assertEqual(cert["subjectAltName"], (("DNS", "localhost"), ("IP Address", "127.0.0.1")))
        self.assertNotEqual(cert["subject"], cert["issuer"])
        days = (ssl.cert_time_to_seconds(cert["notAfter"]) - ssl.cert_time_to_seconds(cert["notBefore"])) / 86400
        self.assertLessEqual(days, 398)
        text = subprocess.run([N._openssl(), "x509", "-noout", "-text", "-in", str(N.WORK_DIR / "tls" / "server.pem")],
                              capture_output=True, text=True).stdout
        self.assertIn("TLS Web Server Authentication", text)
        self.assertNotIn("CA:TRUE", text)

    def test_the_cas_key_is_gone_and_the_rest_is_private(self):
        self.assertEqual(sorted(p.name for p in (N.WORK_DIR / "tls").iterdir()), ["ca.pem", "server.key", "server.pem"])
        for p in (N.WORK_DIR, N.WORK_DIR / "tls", N.WORK_DIR / "tls" / "server.key", N.WORK_DIR / "api-secret"):
            self.assertEqual(p.stat().st_mode & 0o077, 0, p)
        ca = (N.WORK_DIR / "tls" / "ca.pem").read_text()
        N.certificate()
        self.assertEqual((N.WORK_DIR / "tls" / "ca.pem").read_text(), ca, "the simulator keeps trusting the same CA")

    def test_a_client_that_does_not_trust_it_is_noted(self):
        with self.assertRaises(ssl.SSLError):
            self.conn(trust=False).connect()
        for _ in range(50):
            if any(r.get("event") == "tls" for r in N.requests()):
                return
            time.sleep(0.05)
        self.fail("no tls event")

    def test_a_status_for_a_number_of_requests(self):
        since = time.time()
        N.control({"kind": "status", "status": 503, "count": 2, "path": "entries"})
        got = [self.post("/api/v1/entries.json", [ENTRY]), self.post("/api/v1/treatments.json", {"notes": "x"}),
               self.post("/api/v1/entries.json", [ENTRY]), self.post("/api/v1/entries.json", [ENTRY])]
        self.assertEqual(got, [503, 200, 503, 200])
        self.assertIsNone(N.control()["fault"])
        failed = X.filter_rows(N.requests(), status="failed", since=since)
        self.assertEqual([(r["status"], r["fault"]) for r in failed], [(503, "injected status")] * 2)

    def test_a_refusal_closes_the_port_and_open_connections(self):
        kept = self.conn()
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY], kept), 200)
        self.assertFalse(N.control({"kind": "refuse"})["listening"])
        kept.auto_open = 0
        with self.assertRaises((OSError, http.client.HTTPException)):
            self.post("/api/v1/entries.json", [ENTRY], kept)
        with self.assertRaises(ConnectionRefusedError):
            self.post("/api/v1/entries.json", [ENTRY])
        self.assertTrue(N.control({"clear": True})["listening"])
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 200)

    def test_a_refusal_for_a_number_of_connections(self):
        N.control({"kind": "refuse", "count": 1})
        with self.assertRaises(OSError):
            self.post("/api/v1/entries.json", [ENTRY])
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 200)

    def test_a_fault_for_a_time(self):
        N.control({"kind": "status", "status": 500, "seconds": 0.4})
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 500)
        time.sleep(0.45)
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 200)

    def test_a_delay(self):
        N.control({"kind": "delay", "delay": 0.4, "count": 1})
        started = time.time()
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 200)
        self.assertGreaterEqual(time.time() - started, 0.4)

    def test_a_websocket_passes_through(self):
        with contextlib.closing(self.conn()) as c:
            c.connect()
            c.sock.sendall(b"GET /socket.io/?transport=websocket HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                           b"Connection: Upgrade\r\n\r\n")
            self.assertIn(b"101 Switching", c.sock.recv(4096))
            c.sock.sendall(b"hello")
            self.assertEqual(c.sock.recv(100), b"HELLO")

    def test_bad_faults_are_refused_by_the_proxy_too(self):
        for body in ({"kind": "status", "status": 200}, {"kind": "refuse", "path": "x"}, {"kind": "nope"}, {"kind": "delay"}):
            with self.assertRaises(HarnessError, msg=body):
                N.control(body)


class Kept(Running):
    def test_the_secret_and_the_tokens_are_in_nothing_that_is_kept(self):
        secret = N.api_secret()
        self.assertRegex(secret, r"^[A-Za-z0-9]{24}$")
        self.post(f"/api/v1/profile.json?token={secret}", {"deviceToken": "push-token", "teamID": "TEAM123456", "store": {"a": 1}})
        rc, out, _ = th("nightscout", "profile")
        self.assertEqual((rc, json.loads(out)["deviceToken"], json.loads(out)["store"]), (0, X.HIDDEN, {"a": 1}))
        run = self.tmp / "run"
        run.mkdir()
        names = {p.name for p in N.save(run)}
        self.assertEqual(names, {"entries.json", "treatments.json", "devicestatus.json", "profile.json", "requests.jsonl",
                                 "nightscout.log"})
        kept = "".join(p.read_text() for p in (run / "nightscout").iterdir()) + N.STATE_FILE.read_text() \
            + (N.WORK_DIR / "serve.json").read_text()
        for word in (secret, hashlib.sha1(secret.encode()).hexdigest(), "push-token", "TEAM123456", "abcdef'", "PRIVATE KEY"):
            self.assertNotIn(word, kept)
        self.assertIn("env [] secret", kept, "Nightscout gets none of the job's tokens")

    def test_the_commands(self):
        self.post("/api/v1/entries.json", [ENTRY])
        self.post("/api/v1/treatments.json", {"eventType": "Carb Correction", "carbs": 20, "created_at": ENTRY["dateString"]})
        self.assertIn("120 mg/dL  direction=Flat", th("nightscout", "entries")[1])
        self.assertIn("carbs=20", th("nightscout", "treatments")[1])
        self.assertEqual(th("nightscout", "status", "--field", "holds.entries")[1].strip(), "1")
        self.assertIn("HTTP 503 for POST entries, 3 more", th("nightscout", "fail", "--status", "503", "--count", "3", "--path",
                                                              "entries", "--method", "post")[1])
        self.assertEqual(self.post("/api/v1/entries.json", [ENTRY]), 503)
        self.assertIn("-> 503 (injected status)", th("nightscout", "requests", "--status", "5xx")[1])
        self.assertEqual(th("nightscout", "requests", "--status", "failed", "--count")[1].strip(), "1")
        self.assertIn("in force: HTTP 503", th("nightscout", "fail")[1])
        self.assertEqual(th("nightscout", "fail", "--clear")[1].strip(), "cleared")
        self.assertIn("Nightscout up", th("nightscout", "log", "--grep", "up on")[1])

    def test_a_jobs_agent_cannot_start_or_stop_it(self):
        with mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"}):
            for sub in ("start", "stop"):
                rc, _, err = th("nightscout", sub)
                self.assertEqual(rc, 2)
                self.assertIn("refused", err)
        self.assertTrue(N.current())

    def test_only_the_api_is_read(self):
        with self.assertRaises(HarnessError):
            N.ns_get("sim", "/index.html")


class StartAndStop(Running):
    def test_a_new_start_is_empty_with_a_new_secret_and_a_stop_leaves_neither(self):
        self.post("/api/v1/entries.json", [ENTRY])
        old, pid = N.api_secret(), self.state["pid"]
        type(self).state = N.start(self.prepared)
        self.assertNotEqual(N.api_secret(), old)
        self.assertEqual((N.collection("entries"), N.requests()), ([], []))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertTrue(N.stop())
        self.assertFalse((N.WORK_DIR / "api-secret").exists() or (N.WORK_DIR / "db").exists() or N.STATE_FILE.exists())
        with self.assertRaises(HarnessError):
            N.status()
        type(self).state = N.start(self.prepared)

    def test_one_that_dies_says_so(self):
        with mock.patch.object(N, "node", return_value=(script(self.tmp / "broken", "raise SystemExit(3)"), 22)):
            with self.assertRaisesRegex(HarnessError, "Nightscout exited \\(3\\)"):
                N.start(self.prepared)
        type(self).state = N.start(self.prepared)


class Built(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def config(self, **kw):
        p = mock.patch.dict(N.CONFIG.values, kw)
        p.start()
        self.addCleanup(p.stop)

    def archive(self, program: str) -> bytes:
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for name, text in (("mongodb/README", "x"), ("mongodb/bin/mongos", "no"), ("mongodb/bin/mongod", program)):
                info = tarfile.TarInfo(name)
                info.size = len(text)
                tar.addfile(info, io.BytesIO(text.encode()))
        return out.getvalue()

    def fetch(self, data: bytes, sha: str):
        with mock.patch.object(N, "cache_dir", return_value=self.tmp), mock.patch.object(N, "_arch", return_value="arm64"), \
                mock.patch.object(N, "_need_space"), mock.patch.dict(N.MONGODB_SHA256, arm64=sha), \
                mock.patch("urllib.request.urlopen", return_value=io.BytesIO(data)):
            return N.mongod()

    def test_mongod_is_checked_and_kept(self):
        data = self.archive(f"#!{sys.executable}\nprint('db version v{N.MONGODB}')\n")
        got = self.fetch(data, hashlib.sha256(data).hexdigest())
        self.assertTrue(os.access(got, os.X_OK))
        self.assertEqual([p.name for p in self.tmp.iterdir()], [got.name], "nothing else of the archive, no leftovers")
        self.assertEqual(self.fetch(b"", ""), got, "the second time nothing is fetched")

    def test_a_download_with_another_checksum_is_not_used(self):
        with self.assertRaisesRegex(HarnessError, "not the pinned"):
            self.fetch(self.archive("x"), "0" * 64)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_mongod_that_does_not_run_is_not_kept(self):
        data = self.archive(f"#!{sys.executable}\nraise SystemExit(1)\n")
        with self.assertRaisesRegex(HarnessError, "does not run here"):
            self.fetch(data, hashlib.sha256(data).hexdigest())
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_full_disk_is_said_before_anything_is_fetched(self):
        with mock.patch("shutil.disk_usage", return_value=Namespace(free=300 * 2**20)):
            with self.assertRaisesRegex(HarnessError, "300 MB are"):
                N._need_space(self.tmp)

    def test_other_machines_are_refused_clearly(self):
        with mock.patch("platform.machine", return_value="riscv"), self.assertRaisesRegex(HarnessError, "TH_NIGHTSCOUT_MONGOD"):
            N._arch()

    def test_an_old_node_is_refused(self):
        with mock.patch.object(N, "which", return_value="/bin/node"), \
                mock.patch.object(N, "run", return_value=Namespace(stdout="v18.20.1\n")):
            with self.assertRaisesRegex(HarnessError, "Node.js 20 or newer"):
                N.node()
        with mock.patch.object(N, "which", return_value=None), self.assertRaisesRegex(HarnessError, "on the PATH"):
            N.node()

    def test_the_cache_falls_back_to_the_build_directory(self):
        self.config(TH_NIGHTSCOUT_CACHE="/dev/null/nowhere", TH_BUILD_DIR=str(self.tmp))
        self.assertEqual(N.cache_dir(), self.tmp / "nightscout")
        self.config(TH_NIGHTSCOUT_CACHE=str(self.tmp / "shared"))
        self.assertEqual(N.cache_dir(), self.tmp / "shared")

    def test_a_tag_that_moved_is_not_built(self):
        def fake_run(cmd, **kw):
            if cmd[1] == "clone":
                Path(cmd[-1]).mkdir()
            return Namespace(stdout="f" * 40 + "\n", returncode=0)
        with mock.patch.object(N, "cache_dir", return_value=self.tmp), mock.patch.object(N, "node", return_value=(Path("n"), 22)), \
                mock.patch.object(N, "_need_space"), mock.patch.object(N, "run", side_effect=fake_run):
            with self.assertRaisesRegex(HarnessError, "not the pinned"):
                N.server()
        self.assertEqual(list(self.tmp.iterdir()), [])


class Options(unittest.TestCase):
    def fail(self, *argv):
        with mock.patch.object(N, "control", return_value={"fault": None}) as control:
            rc, out, err = th("nightscout", "fail", *argv)
        return rc, (control.call_args[0][0] if control.called else None), err

    def test_fail(self):
        self.assertEqual(self.fail("--status", "503", "--for", "60")[1], {"kind": "status", "status": 503, "seconds": 60.0})
        self.assertEqual(self.fail("--refuse", "--count", "2")[1], {"kind": "refuse", "count": 2})
        self.assertEqual(self.fail("--delay", "20", "--path", "")[1], {"kind": "delay", "delay": 20.0, "path": ""})
        self.assertEqual(self.fail("--clear")[1], {"clear": True})
        self.assertIsNone(self.fail()[1])
        for bad in (["--status", "503", "--refuse"], ["--status", "200"], ["--clear", "--count", "1"], ["--count", "2"],
                    ["--refuse", "--path", "x"], ["--delay", "0"], ["--status", "500", "--count", "0"]):
            rc, sent, _ = self.fail(*bad)
            self.assertTrue(rc, bad)
            self.assertIsNone(sent, bad)

    def test_connect_and_open_are_for_trio_on_the_simulator(self):
        from harness import apps
        for sub in ("connect", "open"):
            with self.assertRaisesRegex(HarnessError, "simulator only"):
                C._simulator(None, "rooted-vnc", sub)
            with mock.patch.object(apps, "current", return_value=apps.APPS["loop"]), self.assertRaisesRegex(HarnessError, "Trio only"):
                C._simulator(None, "sim", sub)

    def test_what_counts_as_a_request(self):
        row = {"t": 1.0, "time": "2026-12-29T14:18:30.756", "method": "GET", "status": 200, "ms": 1}
        rows = [{**row, "path": "/bundle/app.js"}, {**row, "path": "/api/v1/entries.json?count=3"}, {**row, "path": "/api/v1/x", "status": 502},
                {"t": 1.0, "time": row["time"], "event": "fault", "note": "set"}]
        self.assertEqual(len(X.filter_rows(rows)), 3)
        self.assertEqual(len(X.filter_rows(rows, everything=True)), 4)
        self.assertEqual([r["path"] for r in X.filter_rows(rows, status="ok")], ["/api/v1/entries.json?count=3"])
        self.assertEqual([r["status"] for r in X.filter_rows(rows, status="5xx")], [502])

    def test_secrets_in_a_path_or_a_body(self):
        self.assertEqual(X.redact_path("/api/v1/x?count=2&token=abc&secret=d"), "/api/v1/x?count=2&token=(hidden)&secret=(hidden)")
        self.assertEqual(X.loggable_body(b'{"a": [{"API_SECRET": "x", "deviceToken": "", "key": 1}]}'),
                         {"a": [{"API_SECRET": X.HIDDEN, "deviceToken": "", "key": 1}]})
        self.assertIn("not JSON", X.loggable_body(b"secret=abc"))


class Daemon(unittest.TestCase):
    def test_what_the_sandbox_needs_goes_through_the_sim_daemon(self):
        from harness import daemon as D
        self.assertEqual(D.NIGHTSCOUT_CALLS, {"ns_get", "ns_control"})
        with mock.patch("harness.daemon.is_running", return_value=True), \
                mock.patch.object(D.RemoteDriver, "_call", return_value=[ENTRY]) as call:
            self.assertEqual(N.collection("entries", 5), [ENTRY])
        call.assert_called_once_with("ns_get", "/api/v1/entries.json?count=5")
        self.assertIn("trust_root_cert", D.ALLOWED_PRIVATE)


# ---------------- Trio's screens -----------------

class FakeTrio:
    """Trio's Settings, as far as the flow goes: screens as lists of (label, role), a field that takes typing."""
    kind = "sim"
    scale = 1.0
    URL = "https://localhost:4242"

    def __init__(self, connected="", refuse=None, garble=0, banners=0, lost=0):
        self.lost = lost            # of the taps on each row, button and switch, how many do nothing at first
        self.tapped = {}
        self.banners = banners      # taps at the back button that a notification takes
        self.screen, self.url, self.secret, self.on, self.focus = "home", connected, "", set(), None
        self.connected, self.refuse, self.garble, self.message = bool(connected), refuse, garble, ""
        self.trusted = []

    def trust_root_cert(self, path):
        self.trusted.append(path)

    def rows(self):
        return {"home": [], "settings": [("Services", "Cell", "")], "services": [("Nightscout", "Button", "")],
                "nightscout": [("Connect", "Button", "connected" if self.connected else "not connected"),
                               ("Upload", "Button", ""), ("Fetch", "Button", "")],
                "connect": [("Connect to Nightscout", "StaticText", ""), ("", "TextField", self.url or "URL"),
                            ("", "SecureTextField", "•" * len(self.secret) or "API secret"), (self.message, "StaticText", ""),
                            ("Disconnect and Remove" if self.connected else "Connect to Nightscout", "Button", "")],
                "upload": [(t, "Switch", "1" if t in self.on else "0") for t in
                           (*NF.SWITCHES, "Upload CGM Sensor States")]}[self.screen]

    def ui_tree(self):
        return [UINode(label, value, "", role, True, 0, 200 + 100 * i, 400, 60) for i, (label, role, value) in enumerate(self.rows())]

    def find(self, text, *, exact=False, role=None):
        return [n for n in self.ui_tree() if n.matches(text, exact=exact) and (not role or role.lower() in n.role.lower())]

    def screen_size(self):
        return 400, 900

    def scroll(self, *a):
        pass

    def tap(self, x, y):
        if y < 150:
            if self.banners:
                self.banners -= 1
                return
            self.screen = {"connect": "nightscout", "upload": "nightscout"}[self.screen]
            return
        node = next(n for n in self.ui_tree() if n.y <= y < n.y + 60)
        self.tapped[node.label] = self.tapped.get(node.label, 0) + 1
        if self.tapped[node.label] <= self.lost and "TextField" not in node.role:
            return
        nexts = {"Services": "services", "Nightscout": "nightscout", "Connect": "connect", "Upload": "upload"}
        if node.role in ("TextField", "SecureTextField"):
            self.focus = "secret" if node.role.startswith("Secure") else "url"
        elif node.role == "Switch":
            assert x > 350, "only the switch at the row's end takes a tap"
            self.on ^= {node.label}
        elif node.label == "Disconnect and Remove":
            self.connected, self.url = False, ""
        elif node.label == "Connect to Nightscout" and node.role == "Button":
            self.connected, self.message = not self.refuse, self.refuse or "Connected!"
        elif node.label in nexts:
            self.screen = nexts[node.label]

    def type_text(self, text):
        for ch in text:
            setattr(self, self.focus, getattr(self, self.focus)[:-1] if ch == "\b" else getattr(self, self.focus) + ch)
        if self.focus == "url" and self.garble:
            self.garble -= 1
            self.url = self.url[:-3]

    def key(self, name):
        pass


class Flow(unittest.TestCase):
    def setUp(self):
        self.steps = []
        for p in (mock.patch.object(NF.F, "step", side_effect=lambda run, drv, action, note="": self.steps.append((action, note))),
                  mock.patch.object(NF.F, "reset_to_home", side_effect=lambda drv, run=None: setattr(drv, "screen", "home")),
                  mock.patch.object(NF.F, "back_to_home", side_effect=lambda drv, hops=4: setattr(drv, "screen", "home")),
                  mock.patch.object(NF.F, "open_settings", side_effect=lambda drv: setattr(drv, "screen", "settings")),
                  mock.patch.object(N, "current", return_value={"url": FakeTrio.URL, "ca": "/ca.pem"}),
                  mock.patch.object(N, "api_secret", return_value="s3cretS3cret"),
                  mock.patch.object(N, "wait_for_request", return_value={"time": "2026-12-29T14:18:30.756"}),
                  mock.patch.object(NF.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)

    def test_it_connects_and_turns_uploading_on(self):
        drv = FakeTrio()
        NF.connect(drv)
        self.assertEqual((drv.url, drv.secret, drv.connected, drv.on), (FakeTrio.URL, "s3cretS3cret", True, set(NF.SWITCHES)))
        self.assertEqual((drv.trusted, drv.screen), (["/ca.pem"], "home"))
        self.assertNotIn("s3cret", str(self.steps))

    def test_a_banner_over_the_back_button_is_waited_out(self):
        drv = FakeTrio(banners=2)
        NF.connect(drv)
        self.assertEqual(drv.on, set(NF.SWITCHES))
        with self.assertRaisesRegex(HarnessError, "does not leave"):
            NF.connect(FakeTrio(banners=99))

    def test_lost_taps_are_tapped_again(self):
        drv = FakeTrio(lost=1)
        clock = iter(range(0, 10 ** 6, 5))
        with mock.patch.object(NF.time, "time", side_effect=lambda: next(clock)):
            NF.connect(drv)
        self.assertEqual((drv.connected, drv.on), (True, set(NF.SWITCHES)))
        with self.assertRaisesRegex(HarnessError, "'Services' did not open"):
            NF.connect(FakeTrio(lost=99))

    def test_a_switch_that_never_turns_is_an_error(self):
        drv = FakeTrio()
        drv.screen, drv.lost = "upload", 99
        with self.assertRaisesRegex(HarnessError, "did not turn on .tapped"):
            NF._turn_on(drv, NF.SWITCHES[0])

    def test_it_ends_on_the_home_screen_whatever_the_tab_bar_says(self):
        NF.F.reset_to_home.side_effect = lambda drv, run=None: True     # sees the tab bar, and leaves Upload in front
        drv = FakeTrio()
        NF.connect(drv)
        self.assertEqual(drv.screen, "home")

    def test_a_field_typed_wrong_is_typed_again(self):
        drv = FakeTrio(garble=1)
        NF.connect(drv)
        self.assertEqual(drv.url, FakeTrio.URL)

    def test_an_earlier_address_is_replaced_and_the_same_one_left(self):
        drv = FakeTrio(connected="https://localhost:1")
        NF.connect(drv)
        self.assertEqual((drv.url, drv.connected), (FakeTrio.URL, True))
        drv = FakeTrio(connected=FakeTrio.URL)
        drv.on = {NF.SWITCHES[0]}
        NF.connect(drv)
        self.assertEqual((drv.secret, drv.on), ("", set(NF.SWITCHES)), "not typed again; the switch that was on stays on")

    def test_trios_error_is_the_flows(self):
        with self.assertRaisesRegex(HarnessError, "Error: The certificate"):
            NF.connect(FakeTrio(refuse="Error: The certificate for this server is invalid"))

    def test_a_profile_that_did_not_come_is_said(self):
        N.wait_for_request.side_effect = lambda method, path, **kw: None if "profile" in path else {"n": 1}
        NF.connect(FakeTrio())
        self.assertEqual(self.steps[-1][0], "nightscout-no-profile")

    def test_nothing_uploaded_is_an_error(self):
        N.wait_for_request.return_value = None
        with self.assertRaisesRegex(HarnessError, "nothing it uploaded"):
            NF.connect(FakeTrio())


# ---------------- the run -----------------

def e2e(*argv):
    with mock.patch.object(pipeline, "run_stages", return_value=(0, None, None, None)) as stages, \
            mock.patch("harness.busy.hold", return_value=__import__("contextlib").nullcontext()):
        pipeline.main([*argv, "--yes", "--no-agent"])
    return stages.call_args[0][0]


class Pipeline(unittest.TestCase):
    def test_it_is_off_unless_asked_for(self):
        self.assertFalse(e2e("--mode", "simulator", "--branch", "dev").nightscout)
        self.assertTrue(e2e("--mode", "simulator", "--branch", "dev", "--nightscout").nightscout)

    def test_a_phone_and_loop_are_refused(self):
        with self.assertRaisesRegex(HarnessError, "needs --mode simulator"):
            e2e("--mode", "rooted-vnc", "--nightscout")
        from harness import apps
        before = N.CONFIG.values["TH_APP"]
        try:
            with mock.patch.dict(os.environ), self.assertRaisesRegex(HarnessError, "is for Trio"):
                e2e("--app", "loop", "--mode", "simulator", "--nightscout")
        finally:
            N.CONFIG.values["TH_APP"] = before
            self.assertEqual(apps.current().key, before)

    def test_a_run_without_one_stops_what_an_earlier_run_left(self):
        args = Namespace(nightscout=False)
        with mock.patch.object(N, "record", return_value={"pid": 1}), mock.patch.object(N, "stop") as stop, \
                mock.patch.object(N, "start") as start:
            pipeline.stage_nightscout(args, mock.Mock(), mock.Mock())
        stop.assert_called_once_with()
        start.assert_not_called()
        with mock.patch.object(N, "record", return_value=None), mock.patch.object(N, "stop") as stop:
            pipeline.stage_nightscout(args, mock.Mock(), mock.Mock())
        stop.assert_not_called()

    def test_therapy_settings_are_seeded_where_there_are_none(self):
        from harness.flows import trio
        with tempfile.TemporaryDirectory() as d:
            settings = Path(d) / "Documents" / "settings"
            settings.mkdir(parents=True)
            (settings / "basal_profile.json").write_text("[]")
            drv = mock.Mock(app_data_container=mock.Mock(return_value=Path(d)))
            written = trio.preseed_therapy_settings(drv, "b")
            self.assertEqual({p.stem for p in written}, {"insulin_sensitivities", "bg_targets", "carb_ratios"})
            self.assertEqual((settings / "basal_profile.json").read_text(), "[]", "what the app has is kept")
            self.assertEqual(trio.preseed_therapy_settings(drv, "b"), [])

    def test_a_failed_connection_is_a_setup_problem_for_the_agent(self):
        run, problems = mock.Mock(meta={"nightscout": {"version": "15.0.9", "connected": False}}), []
        with mock.patch.object(NF, "connect", side_effect=HarnessError("no")), \
                mock.patch.object(pipeline, "setup_problem", side_effect=lambda r, d, p, what, e: p.append(what)):
            pipeline.connect_nightscout(Namespace(), mock.Mock(), run, problems)
        self.assertIn("nightscout connect", problems[0])
        run.update_meta.assert_not_called()

    def test_the_agents_notes_say_whether_it_is_connected(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(N.agent_notes(d), "")
            for connected, words in ((True, "has connected Trio"), (False, "not connected")):
                (Path(d) / "run.json").write_text(json.dumps({"nightscout": {"version": "15.0.9", "connected": connected}}))
                notes = N.agent_notes(d)
                self.assertIn(words, notes)
                self.assertNotRegex(notes, r"\{(version|state)\}")

    def test_count_is_of_all_it_holds(self):
        from harness import cli, nightscoutcli
        for argv, n in ((["--count"], 100000), ([], 20), (["--last", "5", "--count"], 5)):
            args = cli.build_parser().parse_args(["nightscout", "entries", *argv])
            with mock.patch.object(N, "collection", return_value=[]) as got, mock.patch("builtins.print"):
                nightscoutcli.run(args, None, None, "sim")
            got.assert_called_once_with("entries", n)

    def test_every_command_the_notes_name_exists(self):
        from harness import cli
        p = cli.build_parser()
        text = (REPO_ROOT / "ci" / "agent-nightscout.md").read_text()
        commands = [c for c in re.findall(r"`(?:\./trio-test-harness )?(nightscout [^`]+)`", text) if "|" not in c]
        self.assertGreater(len(commands), 10)
        for c in commands:
            p.parse_args(__import__("shlex").split(c))


class WebUI(unittest.TestCase):
    def test_the_form(self):
        self.assertFalse(webui.Manager.validate({"target": "simulator"})["nightscout"])
        self.assertTrue(webui.Manager.validate({"target": "simulator", "nightscout": True})["nightscout"])
        for bad in ({"target": "rooted-vnc"}, {"target": "simulator", "app": "loop"}):
            with self.assertRaises(ValueError):
                webui.Manager.validate({**bad, "nightscout": True})


if __name__ == "__main__":
    unittest.main()
