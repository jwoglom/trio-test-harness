"""Daemon mode: keep one driver (VNC connection / WDA session) alive in a
background process and let every `th` invocation reuse it.

    th daemon start --target device     # forks; socket config.daemon_socket("device") (/private/tmp/th-<checkout>/)
    th daemon status|stop

When the socket answers a ping, `cli.get_driver()` transparently returns a
RemoteDriver proxy, so all commands (shot, tap, tap-text, flows, ...) use the
persistent connection. Protocol: one JSON object per line over a Unix socket:
  {"method": "tap", "args": [x, y], "kwargs": {}}  ->  {"ok": true, "result": ...}
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .appdebug import REMOTE as DEBUG_CALLS
from .faketandem import REMOTE as FAKETANDEM_CALLS
from .g7 import REMOTE as G7_CALLS
from .libre3 import REMOTE as LIBRE3_CALLS
from .nightscout import REMOTE as NIGHTSCOUT_CALLS
from .pod import REMOTE as POD_CALLS
from .triodocs import REMOTE as DOCS_CALLS
from .config import REPO_ROOT, daemon_socket
from .driver import Driver, UINode
from .util import HarnessError, log

SOCK_DIR = REPO_ROOT / "runs" / ".tmp"
ALLOWED_PRIVATE = {"unlock", "is_dark", "status", "spotlight", "open_app_via_spotlight", "long_press", "power", "paste_text", "wake", "boot", "launch",
                   "terminate", "install", "uninstall", "is_installed", "open_url", "trust_root_cert", "app_data_container",
                   "app_group_containers",
                   "defaults_write", "ensure_wda", "describe_point"}
# Calls that act on the app. One that timed out may still have happened (a tap reached the app although its answer
# never came), so it is not repeated: a second tap could press whatever the first one opened.
INPUT_METHODS = {"tap", "multi_tap", "swipe", "drag", "scroll", "type_text", "key", "home", "tap_text", "tap_element",
                 "long_press", "lock", "unlock", "paste_text", "press_button", "crown"}


def sock_path(target: str) -> Path:
    return daemon_socket(target)


def _socket_dir() -> Path:
    """The sockets' directory, ours alone: /tmp is shared, and whoever owns it could answer for the daemon."""
    d = daemon_socket("x").parent
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = d.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise HarnessError(f"{d} is not this user's alone (owner {st.st_uid}, mode {oct(st.st_mode & 0o777)}); remove it")
    return d


def pid_path(target: str) -> Path:
    return SOCK_DIR / f"daemon-{target}.pid"


def log_path(target: str) -> Path:
    return SOCK_DIR / f"daemon-{target}.log"


# ---------------- serialization -----------------

def _encode(obj):
    if isinstance(obj, Path):
        return {"__path__": str(obj)}
    if isinstance(obj, UINode):
        return {"__uinode__": obj.__dict__}
    if isinstance(obj, tuple):
        return {"__tuple__": [_encode(x) for x in obj]}
    if isinstance(obj, list):
        return [_encode(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _encode(v) for k, v in obj.items()}
    return obj


def _decode(obj):
    if isinstance(obj, dict):
        if "__path__" in obj:
            return Path(obj["__path__"])
        if "__uinode__" in obj:
            return UINode(**obj["__uinode__"])
        if "__tuple__" in obj:
            return tuple(_decode(x) for x in obj["__tuple__"])
        return {k: _decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode(x) for x in obj]
    return obj


# ---------------- server -----------------

def _make_driver(target: str) -> Driver:
    if target == "sim":
        from .sim import SimulatorDriver
        return SimulatorDriver()
    if target == "iphone-usb":
        from .mirror import MirrorDriver
        return MirrorDriver()
    if target == "watch":
        from .watch import WatchDriver
        return WatchDriver()
    from .vnc import VNCDriver
    return VNCDriver()


def serve(target: str) -> None:
    sp, pp = sock_path(target), pid_path(target)
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    _socket_dir()
    if sp.exists():
        sp.unlink()
    drv = _make_driver(target)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sp))
    srv.listen(4)
    pp.write_text(str(os.getpid()))
    log(f"daemon[{target}] listening on {sp}")

    def _shutdown(*_):
        log(f"daemon[{target}] shutting down")
        try:
            close = getattr(drv, "close", None)
            if close:
                close()
        finally:
            for p in (sp, pp):
                if p.exists():
                    p.unlink()
            sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    while True:
        try:
            conn, _ = srv.accept()
        except OSError as e:
            log(f"daemon[{target}] accept failed: {e}"); time.sleep(0.2); continue
        try:
            drv = _serve_connection(conn, drv, target, _shutdown)
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            log(f"daemon[{target}] client connection dropped: {e}")   # a killed CLI must not kill the daemon
        except SystemExit:
            raise


def _timed_out(e: BaseException) -> bool:
    from .wda import timed_out
    return timed_out(e)


def _reset(drv, e: BaseException) -> bool:
    """The driver's reset after a failed call: `recover` (the simulator restarts a stuck WebDriverAgent), else `close`.
    Returns whether it restarted something."""
    recover = getattr(drv, "recover", None)
    if recover:
        return bool(recover(e))
    close = getattr(drv, "close", None)
    if close:
        close()
    return False


def restart_driver(drv, target: str):
    """`th daemon restart` from a job's sandbox: a new driver, and the simulator's WebDriverAgent restarted, in this
    process. A daemon stopped from the sandbox cannot be started again there (its new process runs in the sandbox,
    without the simulator's tools or faketandem's port), so the daemon itself never stops. The old driver is kept if
    the new one fails."""
    recover = getattr(drv, "recover", None)
    if recover:
        recover(None, force=True)
    close = getattr(drv, "close", None)
    if close:
        close()
    new = _make_driver(target)
    log(f"daemon[{target}] restarted its driver")
    return new


def _serve_connection(conn, drv, target, _shutdown):
    """Answers one client's requests; returns the driver, a new one after a `restart` request."""
    if True:
        with conn, conn.makefile("rwb") as f:
            for line in f:
                try:
                    req = json.loads(line)
                    method, args, kwargs = req["method"], _decode(req.get("args", [])), _decode(req.get("kwargs", {}))
                    if method == "ping":
                        resp = {"ok": True, "result": {"target": target, "pid": os.getpid(), "kind": drv.kind}}
                    elif method == "restart":
                        drv = restart_driver(drv, target)
                        resp = {"ok": True, "result": {"target": target, "pid": os.getpid(), "kind": drv.kind}}
                    elif method == "app_files":      # `th logs` from a sandbox that can reach only this socket
                        from .applogs import read_files
                        resp = {"ok": True, "result": read_files(target, *args, **kwargs)}
                    elif method in DEBUG_CALLS:      # `th oslog/crashes/files/perf` (harness/appdebug.py), same reason
                        from . import appdebug
                        resp = {"ok": True, "result": _encode(getattr(appdebug, method)(target, *args, **kwargs))}
                    elif method in DOCS_CALLS:        # `th docs`, when the sandbox's network proxy fails it
                        from . import triodocs
                        resp = {"ok": True, "result": triodocs.docs_fetch(target, *args, **kwargs)}
                    elif method in FAKETANDEM_CALLS:  # `th faketandem`: faketandem's API is TCP, which the sandbox denies
                        from . import faketandem
                        resp = {"ok": True, "result": _encode(getattr(faketandem, method)(target, *args, **kwargs))}
                    elif method in POD_CALLS:         # `th pod`: the same, and a new pod has to start out here
                        from . import pod
                        resp = {"ok": True, "result": _encode(getattr(pod, method)(target, *args, **kwargs))}
                    elif method in LIBRE3_CALLS:      # `th libre3`: the same
                        from . import libre3
                        resp = {"ok": True, "result": _encode(getattr(libre3, method)(target, *args, **kwargs))}
                    elif method in G7_CALLS:          # `th g7`: the same
                        from . import g7
                        resp = {"ok": True, "result": _encode(getattr(g7, method)(target, *args, **kwargs))}
                    elif method in NIGHTSCOUT_CALLS:  # `th nightscout`: TCP too
                        from . import nightscout
                        resp = {"ok": True, "result": _encode(getattr(nightscout, method)(target, *args, **kwargs))}
                    elif method == "shutdown":
                        f.write(b'{"ok": true, "result": "bye"}\n'); f.flush()
                        _shutdown()
                    else:
                        if method.startswith("_") and method not in ALLOWED_PRIVATE:
                            raise HarnessError(f"method {method} not allowed")
                        fn = getattr(drv, method)
                        if not callable(fn):        # a property, such as SimulatorDriver.udid
                            if args or kwargs:
                                raise HarnessError(f"{method} is not a method")
                            resp = {"ok": True, "result": _encode(fn)}
                        else:
                            try:
                                result = fn(*args, **kwargs)
                            except (OSError, HarnessError) as e:
                                # connection probably died (phone slept, VNC restarted, WebDriverAgent hung): reset
                                # and retry once
                                log(f"daemon[{target}] {method} failed ({e}); reconnecting")
                                restarted = _reset(drv, e)
                                if _timed_out(e) and method in INPUT_METHODS:
                                    raise HarnessError(
                                        f"{method} got no answer in time ({e})."
                                        + (" WebDriverAgent was stuck and has been restarted, so the next command "
                                           "should work." if restarted else "")
                                        + f" The {method} may still have reached the app: take a screenshot before "
                                        "repeating it.") from e
                                result = fn(*args, **kwargs)
                            resp = {"ok": True, "result": _encode(result)}
                except Exception as e:  # noqa: BLE001
                    resp = {"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]}
                f.write((json.dumps(resp) + "\n").encode()); f.flush()
    return drv


# ---------------- client -----------------

def is_running(target: str, timeout: float = 2.0) -> bool:
    try:
        RemoteDriver(target, timeout=timeout).ping()
        return True
    except Exception:  # noqa: BLE001
        return False


class RemoteDriver(Driver):
    """Proxy that forwards every driver method to the daemon."""

    def __init__(self, target: str, timeout: float = 600.0):
        self.target = target
        self.kind = {"sim": "sim", "iphone-usb": "mirror", "watch": "watch"}.get(target, "device")
        self._timeout = timeout

    def _call(self, method: str, *args, **kwargs):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self._timeout)
        s.connect(str(sock_path(self.target)))
        with s, s.makefile("rwb") as f:
            f.write((json.dumps({"method": method, "args": _encode(list(args)), "kwargs": _encode(kwargs)}) + "\n").encode())
            f.flush()
            line = f.readline()
        if not line:
            raise HarnessError("daemon closed the connection")
        resp = json.loads(line)
        if not resp.get("ok"):
            err = resp.get("error", "daemon error")
            if err.startswith("LookupError"):
                raise LookupError(err.split(": ", 1)[-1])
            raise HarnessError(err)
        return _decode(resp.get("result"))

    def ping(self) -> dict:
        return self._call("ping")

    @property
    def udid(self) -> str:
        # `__getattr__` would hand back a function for this property of the drivers.
        return self._call("udid")

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: self._call(name, *a, **k)

    # Driver's helper methods (find/tap_text/wait_for_text/scroll) are implemented in terms of the
    # primitives; forwarding them whole to the daemon keeps a single round-trip and lets the
    # simulator's fast predicate search run server-side.
    def find(self, *a, **k):
        return self._call("find", *a, **k)

    def tap_text(self, *a, **k):
        return self._call("tap_text", *a, **k)

    def tap_element(self, *a, **k):
        return self._call("tap_element", *a, **k)

    def wait_for_text(self, *a, **k):
        return self._call("wait_for_text", *a, **k)

    def scroll(self, *a, **k):
        return self._call("scroll", *a, **k)

    def ui_tree(self, *a, **k):
        return self._call("ui_tree", *a, **k)

    def screenshot(self, path: Path) -> Path:
        return self._call("screenshot", Path(path).resolve())

    def screen_size(self):
        return tuple(self._call("screen_size"))

    def tap(self, x, y, *, duration: float = 0.0):
        return self._call("tap", x, y, duration=duration)

    def multi_tap(self, x, y, count: int = 2, *, interval: float = 0.1):
        return self._call("multi_tap", x, y, count, interval=interval)

    def swipe(self, x1, y1, x2, y2, *, duration: float = 0.3):
        return self._call("swipe", x1, y1, x2, y2, duration=duration)

    def drag(self, x1, y1, x2, y2, *, hold: float = 0.8, duration: float = 0.8, settle: float = 0.5):
        return self._call("drag", x1, y1, x2, y2, hold=hold, duration=duration, settle=settle)

    def type_text(self, text):
        return self._call("type_text", text)

    def key(self, name):
        return self._call("key", name)

    def home(self):
        return self._call("home")

    def wake(self):
        return self._call("wake")

    def boot(self):
        return self._call("boot")

    def launch(self, bundle_id, *, terminate_first: bool = True):
        return self._call("launch", bundle_id, terminate_first=terminate_first)

    def terminate(self, bundle_id):
        return self._call("terminate", bundle_id)

    def install(self, app_path):
        return self._call("install", Path(app_path).resolve())


# ---------------- process management -----------------

def start(target: str, foreground: bool = False) -> None:
    if is_running(target):
        log(f"daemon[{target}] already running")
        return
    if foreground:
        serve(target)
        return
    SOCK_DIR.mkdir(parents=True, exist_ok=True)
    _socket_dir()
    with open(log_path(target), "a") as fh:
        p = subprocess.Popen([sys.executable, "-m", "harness.daemon", "--target", target], stdout=fh, stderr=fh,
                             cwd=str(REPO_ROOT), start_new_session=True)
    deadline = time.time() + 60
    while time.time() < deadline:
        if is_running(target):
            log(f"daemon[{target}] started (pid {p.pid}, log {log_path(target)})")
            return
        if p.poll() is not None:
            break
        time.sleep(0.5)
    tail = log_path(target).read_text()[-1200:] if log_path(target).exists() else ""
    raise HarnessError(f"daemon[{target}] failed to start\n{tail}")


def restart_in_place(target: str) -> dict:
    """Has the running daemon replace its driver (`restart_driver`), the process staying up."""
    return RemoteDriver(target)._call("restart")


def stop(target: str) -> None:
    if is_running(target):
        try:
            RemoteDriver(target, timeout=10)._call("shutdown")
        except Exception:  # noqa: BLE001
            pass
    pp = pid_path(target)
    try:
        # the shutdown above has the daemon remove its pid file as it exits, so it may be gone by now
        os.kill(int(pp.read_text()), signal.SIGTERM)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        pass
    pp.unlink(missing_ok=True)
    sock_path(target).unlink(missing_ok=True)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="device")
    serve(ap.parse_args().target)
