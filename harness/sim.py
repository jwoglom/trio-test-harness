"""SimulatorDriver: drive the iOS Simulator via simctl + idb (facebook/idb).

Coordinates: the harness works in *screenshot pixel* space everywhere so that a
model looking at a PNG can tap what it sees. idb wants logical points, so we
divide by the device scale factor.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .config import CONFIG
from .driver import Driver, UINode, clamp_to_screen
from .util import HarnessError, log, run, which
from . import xcode


def merge_launch_env(*envs: dict[str, str]) -> dict[str, str]:
    """One environment from several: a later value replaces an earlier one, except DYLD_INSERT_LIBRARIES, a
    colon-separated list that every library asked for joins."""
    out: dict[str, str] = {}
    for env in envs:
        for k, v in env.items():
            if k == "DYLD_INSERT_LIBRARIES" and out.get(k) and v not in out[k].split(":"):
                out[k] = f"{out[k]}:{v}"
            else:
                out[k] = v
    return out


class SimulatorDriver(Driver):
    kind = "sim"

    def __init__(self, udid: str | None = None):
        self._udid = udid or xcode.ensure_simulator()["udid"]
        self._scale: float | None = None
        self._size: tuple[int, int] | None = None
        self._env = xcode.developer_env()
        self._wda = None

    @property
    def udid(self) -> str:
        # follows `th watch pair` / `th watch model` from any process, a daemon's driver included
        f = xcode.SIM_CURRENT_FILE
        if f.exists() and (cur := f.read_text().strip()) and cur != self._udid:
            self._udid, self._scale, self._size, self._wda = cur, None, None, None
        return self._udid

    # ---- backend: WebDriverAgent (preferred) or idb ----
    @property
    def wda(self):
        """WDAClient if the runner is up (start it with `th wda start`), else None."""
        if self._wda is None:
            from . import wda as W
            if W.is_running():
                self._wda = W.WDAClient()
        return self._wda

    def ensure_wda(self):
        from . import wda as W
        if not W.is_running():
            W.start(self.udid)
        self._wda = W.WDAClient()
        return self._wda

    # `th wda start|stop|restart|status` go through these when a daemon runs: the agent's sandbox reaches only the
    # daemon's socket, not the runner's process or its port.
    def start_wda(self) -> None:
        from . import wda as W
        W.start(self.udid)
        self._wda = None

    def stop_wda(self) -> None:
        from . import wda as W
        W.stop()
        self._wda = None

    def wda_running(self) -> bool:
        from . import wda as W
        return W.is_running()

    def wda_new_session(self) -> None:
        """Begin a new WebDriverAgent session on the app now in front. A session holds on to the app that was in front
        when it began, and its swipes fail ("stale element reference") once that app has been closed."""
        if self.wda:
            self.wda.session()

    def recover(self, error: BaseException | None = None, *, force: bool = False) -> bool:
        """The daemon's reset after a failed call, and `th daemon restart`'s (`force`). Restarts the runner when it
        has stopped answering or the call timed out: a runner still busy with one request answers /status but no other
        request until it is done, so it would time out every call after it too. One this driver never started is left
        to `th wda start`. Returns whether it restarted it."""
        from . import wda as W
        self._wda = None
        if not W.PID_FILE.exists():
            return False
        if force or W.timed_out(error) or not W.is_running():
            why = "asked to" if force else f"its request failed ({error})" if error else "it stopped answering"
            log(f"restarting WebDriverAgent: {why}")
            W.stop()
            W.start(self.udid, timeout=W.RESTART_TIMEOUT)
            return True
        return False

    # ---- lifecycle ----
    def boot(self) -> None:
        xcode.boot_simulator(self.udid)
        if self.have_idb():
            run(["idb", "connect", self.udid], env=self._env, check=False, quiet=True)

    _idb_ok: bool | None = None

    def have_idb(self) -> bool:
        """idb is an optional fallback; only trust it if idb_companion actually runs on this CPU."""
        if SimulatorDriver._idb_ok is None:
            ok = bool(which("idb")) and bool(which("idb_companion"))
            if ok:
                try:
                    run(["idb_companion", "--help"], check=False, quiet=True, timeout=20)
                except (OSError, HarnessError):
                    ok = False
            SimulatorDriver._idb_ok = ok
        return SimulatorDriver._idb_ok

    def _idb(self, args: list[str], **kw):
        if not self.have_idb():
            raise HarnessError("idb not installed (brew install facebook/fb/idb-companion; pip install fb-idb)")
        return run(["idb", *args, "--udid", self.udid], env=self._env, **kw)

    def _simctl(self, args: list[str], **kw):
        return xcode.xcrun(["simctl", *args], **kw)

    # ---- scale factor (pixels per point) ----
    @property
    def scale(self) -> float:
        if self._scale is None and self.wda:
            self._scale = self.wda.scale
        if self._scale is None:
            try:
                out = self._idb(["describe", "--json"], quiet=True).stdout
                d = json.loads(out)
                self._scale = float(d.get("screen_dimensions", {}).get("density", 0)) or 3.0
            except Exception:
                self._scale = 3.0
        return self._scale

    def screen_size(self) -> tuple[int, int]:
        _ = self.udid       # follows another pair's phone, which drops the cached size
        if self._size is None:
            self._size = self._read_screen_size()
        return self._size

    def _read_screen_size(self) -> tuple[int, int]:
        if self.have_idb():
            try:
                d = json.loads(self._idb(["describe", "--json"], quiet=True).stdout)["screen_dimensions"]
                return int(d["width"]), int(d["height"])  # pixels
            except Exception:  # noqa: BLE001
                pass
        from PIL import Image
        from .util import tmp_path
        p = self.screenshot(tmp_path("sim-size.png"))
        with Image.open(p) as im:
            return im.width, im.height

    # ---- apps ----
    def install(self, app_path: Path) -> None:
        self._simctl(["install", self.udid, str(app_path)])

    def uninstall(self, bundle_id: str) -> None:
        self._simctl(["uninstall", self.udid, bundle_id], check=False)

    def launch(self, bundle_id: str, *, terminate_first: bool = True) -> None:
        if terminate_first:
            self._simctl(["terminate", self.udid, bundle_id], check=False, quiet=True)
        # simctl passes SIMCTL_CHILD_* on to the app without the prefix: a virtual-pump build finds faketandem there,
        # a `th versionmock set` loads its shim (DYLD_INSERT_LIBRARIES) into the app it was set for, a pod
        # (harness/pod.py) has ImpossiBLE injected the same way, so OmnipodKit talks to it instead of mocking one, and
        # `th permissions grant` (harness/permissions.py) loads the shim that asks for notification and alarm permission
        from . import faketandem, permissions, pod, versionmock
        app_env = merge_launch_env(faketandem.launch_env(), versionmock.simulator_launch_env(self, bundle_id),
                                   pod.launch_env(), permissions.simulator_launch_env(self, bundle_id))
        child = {f"SIMCTL_CHILD_{k}": v for k, v in app_env.items()}
        run(["xcrun", "simctl", "launch", self.udid, bundle_id], env={**self._env, **child})

    def terminate(self, bundle_id: str) -> None:
        self._simctl(["terminate", self.udid, bundle_id], check=False)

    def is_installed(self, bundle_id: str) -> bool:
        cp = self._simctl(["get_app_container", self.udid, bundle_id], check=False, quiet=True)
        return cp.returncode == 0

    def open_url(self, url: str) -> None:
        self._simctl(["openurl", self.udid, url])

    def app_data_container(self, bundle_id: str) -> Path:
        return xcode.app_container(self.udid, bundle_id, "data")

    def app_group_containers(self, bundle_id: str) -> dict[str, Path]:
        """App group id -> its container. The simulator keeps these across reinstalls of the app."""
        cp = self._simctl(["get_app_container", self.udid, bundle_id, "groups"], check=False, quiet=True)
        return {parts[0]: Path(parts[1].strip()) for line in cp.stdout.splitlines()
                if len(parts := line.split(None, 1)) == 2}

    def drop_preferences_cache(self) -> list[str]:
        """Restart the simulator's cfprefsd so UserDefaults written as plist files behind its back are read: it answers
        from memory. The device's launchd_sim starts them again on demand. Returns the pids stopped."""
        import os
        import signal
        killed = []
        for parent in run(["pgrep", "-f", f"launchd_sim.*{self.udid}"], check=False, quiet=True).stdout.split():
            for pid in run(["pgrep", "-P", parent, "cfprefsd"], check=False, quiet=True).stdout.split():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    killed.append(pid)
                except (ProcessLookupError, ValueError):
                    pass
        if not killed:
            log(f"found no cfprefsd under launchd_sim for {self.udid}: preferences written as files may not be read")
        return killed

    # The simulator's BiometricKit answers these notifications (Features ▸ Face ID in Simulator.app).
    FACE_ID = {"enroll": ("com.apple.BiometricKit.enrollmentChanged", "1"),
               "unenroll": ("com.apple.BiometricKit.enrollmentChanged", "0"),
               "match": ("com.apple.BiometricKit_Sim.pearl.match", None),
               "nomatch": ("com.apple.BiometricKit_Sim.pearl.nomatch", None)}

    def face_id(self, action: str) -> None:
        """Enroll a face, or answer a Face ID prompt with a matching or a non-matching one. Without an enrolled face,
        an app's deviceOwnerAuthentication (Trio's and Loop's bolus) asks for a passcode the simulator never takes."""
        if action not in self.FACE_ID:
            raise HarnessError(f"face_id: {action!r} ({' | '.join(self.FACE_ID)})")
        name, state = self.FACE_ID[action]
        if state is not None:
            self._simctl(["spawn", self.udid, "notifyutil", "-s", name, state], quiet=True)
        self._simctl(["spawn", self.udid, "notifyutil", "-p", name], quiet=True)

    def defaults_write(self, bundle_id: str, key: str, value: str, vtype: str = "-string") -> None:
        self._simctl(["spawn", self.udid, "defaults", "write", bundle_id, key, vtype, value])

    # ---- screen ----
    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._simctl(["io", self.udid, "screenshot", "--type=png", str(path)], quiet=True)
        return path

    # ---- input (pixel coords) ----
    def _on_screen(self, x1: int, y1: int, x2: int, y2: int) -> tuple[int, int, int, int]:
        size = self.screen_size()
        a, b = clamp_to_screen(size, x1, y1), clamp_to_screen(size, x2, y2)
        if (*a, *b) != (x1, y1, x2, y2):
            log(f"swipe {x1},{y1} -> {x2},{y2} moved onto the {size[0]}x{size[1]} screen: {a[0]},{a[1]} -> {b[0]},{b[1]}")
        return (*a, *b)

    def _need_input_backend(self) -> None:
        if self.wda is None and not self.have_idb():
            raise HarnessError("no input backend: run `th wda start` (WebDriverAgent) or install idb_companion")

    def tap(self, x: int, y: int, *, duration: float = 0.0) -> None:
        self._need_input_backend()
        if self.wda:
            if duration:
                self.wda.touch_and_hold(x / self.scale, y / self.scale, duration)
            else:
                self.wda.tap(x / self.scale, y / self.scale)
            return
        args = ["ui", "tap", str(int(x / self.scale)), str(int(y / self.scale))]
        if duration:
            args += ["--duration", str(duration)]
        self._idb(args, quiet=True)

    def multi_tap(self, x: int, y: int, count: int = 2, *, interval: float = 0.1) -> None:
        # idb taps one per process, too slow for a multi-tap gesture, so this one needs WebDriverAgent.
        wda = self.wda or self.ensure_wda()
        wda.multi_tap(x / self.scale, y / self.scale, count, interval=interval)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration: float = 0.3) -> None:
        x1, y1, x2, y2 = self._on_screen(x1, y1, x2, y2)
        self._need_input_backend()
        s = self.scale
        if self.wda:
            self.wda.drag(x1 / s, y1 / s, x2 / s, y2 / s, duration)
            return
        self._idb(["ui", "swipe", str(int(x1 / s)), str(int(y1 / s)), str(int(x2 / s)), str(int(y2 / s)),
                   "--duration", str(duration)], quiet=True)

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, hold: float = 0.8, duration: float = 0.8, settle: float = 0.5) -> None:
        x1, y1, x2, y2 = self._on_screen(x1, y1, x2, y2)
        self._need_input_backend()
        s = self.scale
        if self.wda:
            # WDA's dragfromtoforduration presses for `duration` seconds before moving: a long-press drag.
            self.wda.drag(x1 / s, y1 / s, x2 / s, y2 / s, hold)
            return
        self._idb(["ui", "swipe", str(int(x1 / s)), str(int(y1 / s)), str(int(x2 / s)), str(int(y2 / s)),
                   "--duration", str(hold + duration)], quiet=True)

    def type_text(self, text: str) -> None:
        self._need_input_backend()
        if self.wda:
            self.wda.keys(text)
            return
        self._idb(["ui", "text", text], quiet=True)

    def key(self, name: str) -> None:
        # HID usage codes: https://source.android.com/... (idb takes numeric keycodes)
        self._need_input_backend()
        if self.wda:
            chars = {"return": "\n", "enter": "\n", "backspace": "\b", "delete": "\b", "tab": "\t", "space": " "}
            self.wda.keys(chars.get(name.lower(), name))
            return
        codes = {"return": 40, "enter": 40, "backspace": 42, "delete": 42, "tab": 43, "space": 44, "escape": 41}
        self._idb(["ui", "key", str(codes[name.lower()])], quiet=True)

    def home(self) -> None:
        if self.wda:
            self.wda.home()
            return
        self._idb(["ui", "button", "HOME"], quiet=True)

    def lock(self) -> None:
        """Lock the simulator, so screenshots show the Lock Screen and any Live Activity on it."""
        self.ensure_wda().lock()
        time.sleep(1.5)

    def unlock(self) -> None:
        self.ensure_wda().unlock()
        time.sleep(1.0)

    def is_locked(self) -> bool:
        return self.ensure_wda().is_locked()

    def wake(self) -> None:
        pass  # simulator never sleeps

    # ---- notifications ----
    SPRINGBOARD = "com.apple.springboard"

    def open_notification_center(self) -> None:
        """Unlock, then swipe down from the top left, which opens Notification Center over whatever is in front.
        Taps on Lock Screen notifications did nothing in a run (trio-test-harness run 50979088578), so this is the
        place to tap one."""
        if self.is_locked():
            self.unlock()
        wda = self.ensure_wda()
        wda.session()   # a session begun on an app that has since closed does not reach SpringBoard
        w, h = (v / self.scale for v in self.screen_size())
        wda.flick(w * 0.3, 1, w * 0.3, h * 0.6)
        time.sleep(1.0)

    def tap_notification(self, text: str, *, timeout: float = 10.0, attempts: int = 3) -> dict:
        """Tap the notification whose text holds `text` in Notification Center, then wait for an app to come to the
        front. Returns what was tapped and which app is in front, so a tap that opened nothing shows as one.

        A tap on a stack of notifications only expands it, so this taps again (up to `attempts` times) while
        SpringBoard stays in front. Each tap is XCUITest's own tap on the element, which finds a point that takes it."""
        self.open_notification_center()
        wda = self.ensure_wda()
        tapped, front = [], None
        for _ in range(attempts):
            hits = [e for e in wda.find_elements(text) if e.get("enabled", True)]
            if not hits:
                if tapped:
                    break
                raise HarnessError(f"no notification holding {text!r} in Notification Center (`shot` to see it)")
            # The notification is the largest element holding the text; a label inside it may not take taps.
            cell = max(hits, key=lambda e: e["rect"]["width"] * e["rect"]["height"])
            try:
                wda.click_element(cell["id"])
            except HarnessError:
                r = cell["rect"]
                wda.tap(r["x"] + r["width"] / 2, r["y"] + r["height"] / 2)
            tapped.append(cell.get("label") or text)
            deadline = time.time() + timeout / attempts
            while time.time() < deadline:
                time.sleep(0.5)
                front = wda.active_bundle()
                if front and front != self.SPRINGBOARD:
                    return {"tapped": tapped, "front": front, "opened": True}
        return {"tapped": tapped, "front": front, "opened": False}

    # ---- accessibility tree ----
    def ui_tree(self) -> list[UINode]:
        if self.wda:
            return self._wda_tree()
        if not self.have_idb():
            return []
        out = self._idb(["ui", "describe-all", "--json", "--nested"], quiet=True).stdout
        data = json.loads(out)
        nodes: list[UINode] = []

        def walk(n: dict):
            fr = n.get("frame") or {}
            try:
                x, y, w, h = (float(fr.get("x", 0)), float(fr.get("y", 0)), float(fr.get("width", 0)),
                              float(fr.get("height", 0)))
            except Exception:
                x = y = w = h = 0.0
            s = self.scale
            nodes.append(UINode(
                label=n.get("AXLabel") or "", value=str(n.get("AXValue") or ""), identifier=n.get("AXUniqueId") or "",
                role=(n.get("type") or n.get("role") or ""), enabled=bool(n.get("enabled", True)),
                x=int(x * s), y=int(y * s), w=int(w * s), h=int(h * s)))
            for c in n.get("children", []) or []:
                walk(c)

        if isinstance(data, list):
            for n in data:
                walk(n)
        else:
            walk(data)
        return nodes

    def tap_element(self, text: str) -> tuple[int, int] | None:
        if self.wda and self.wda.click(text):
            return None
        return super().tap_element(text)

    def find(self, text: str, *, exact: bool = False, role: str | None = None) -> list[UINode]:
        """Fast path via WDA predicate search; falls back to a full tree walk."""
        if self.wda:
            s = self.scale
            nodes = []
            for e in self.wda.find_elements(text, exact):
                r = e["rect"]
                nodes.append(UINode(label=e.get("label") or "", value=str(e.get("value") or ""),
                                    identifier=e.get("name") or "", role=str(e.get("type") or "").replace("XCUIElementType", ""),
                                    enabled=str(e.get("enabled")).lower() in ("true", "1"),
                                    x=int(r["x"] * s), y=int(r["y"] * s), w=int(r["width"] * s), h=int(r["height"] * s)))
            if role:
                nodes = [n for n in nodes if role.lower() in n.role.lower()]
            return nodes
        return super().find(text, exact=exact, role=role)

    def _wda_tree(self) -> list[UINode]:
        s = self.scale
        nodes: list[UINode] = []

        def walk(n: dict):
            r = n.get("rect") or {}
            nodes.append(UINode(
                label=n.get("label") or "", value=str(n.get("value") or ""), identifier=n.get("name") or "",
                role=n.get("type") or "", enabled=bool(n.get("isEnabled", True)),
                x=int(float(r.get("x", 0)) * s), y=int(float(r.get("y", 0)) * s),
                w=int(float(r.get("width", 0)) * s), h=int(float(r.get("height", 0)) * s)))
            for c in n.get("children") or []:
                walk(c)

        walk(self.wda.source())
        return nodes

    def describe_point(self, x: int, y: int) -> dict:
        s = self.scale
        out = self._idb(["ui", "describe-point", str(int(x / s)), str(int(y / s)), "--json"], quiet=True).stdout
        return json.loads(out)
