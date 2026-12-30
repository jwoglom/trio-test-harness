"""libre3sim, the FreeStyle Libre 3 emulator (https://github.com/LoopKit/libre3sim), as Trio's CGM.

`--cgm libre3` runs the app's LibreLoop against a simulated sensor on the iOS Simulator, the way `--pump pod-*` runs
OmnipodKit against a simulated pod (harness/pod.py, whose ImpossiBLE build, process and daemon helpers this
uses; harness/cgmsim.py has what it shares with the Dexcom G7's):

  the sensor       LoopKit/libre3sim, built with Go. It serves the sensor's Bluetooth on a Unix socket and an HTTP API
                   on a loopback port. The API stands in for the sensor's NFC tag and for the app credential LibreLoop
                   would otherwise download, and it controls the sensor (glucose, disconnects, the sensor's end).
  ImpossiBLE       the CoreBluetooth shims that speak to that socket, injected into the app at launch. Built with
                   libre3sim's own pin and patches, not g7sim's, because one of them (0007) lets IMPOSSIBLE_SOCKET name
                   the socket. So each checkout's sensor has its own, and nothing else on the Mac can be in its way.
  LibreLoop        in a Simulator build scans and gets its credential from LIBRE3SIM_URL instead of NFC and Abbott
                   (LibreLoopSimulator.swift). Trio dev pins a LibreLoop that does; `check_source` refuses a checkout
                   that does not.

The sensor starts already worn (3 hours, by default), so it has readings at once instead of after an hour's warmup. It
sends one a minute. LibreLoop passes one on to the app when 270 s have gone by since the last, so about every fifth;
its log calls the others "throttled".

One sensor runs per checkout, in the background, so it outlives the command that started it. Its record is
runs/.tmp/libre3.json, and while that exists every simulator launch (`SimulatorDriver.launch`) carries `launch_env`. An
app started any other way, such as from its icon, has no ImpossiBLE and never finds the sensor. Its API is reached with
`th libre3 ...`, through the sim daemon when one runs: the agent's sandbox has no network.

The state and key files hold the emulator's made-up private keys. They stay in runs/.tmp; `save` puts only the
sensor's status and log into a run, without the sensor's PIN and NFC answers.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import cgmsim as S
from . import pod as P
from .config import CONFIG, REPO_ROOT
from .util import HarnessError, read_json, write_json

STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3.json"
LOG_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3.log"
SENSOR_STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3-state.json"      # its -state file
KEYS_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3-keys.json"               # its -keys file, kept across sensors
KIND, NAME, SIM = "libre3", "FreeStyle Libre 3", "libre3sim"
CADENCE = "sending a reading a minute"
PREFIX = "TH_LIBRE3SIM"             # its settings (harness/config.py)
NOT_LOOP = "the harness does not drive LibreLoop's setup in Loop, whose default branch has no LibreLoop"
REMOTE = {"libre3_api", "libre3_new"}
AGE_MINUTES, WEAR_DAYS, WARMUP_MINUTES = 180, 14, 60
GLUCOSE_RANGE = (40, 400)           # what the sensor reports; libre3sim clamps to it
ENDS = {"terminated": 6, "replace": 8, "insertion-failure": 3}             # POST /terminate's errorData
SUPPORT_SOURCE = "LibreLoop/LibreLoop/Pairing/LibreLoopSimulator.swift"
SUPPORT_TOKEN = "LIBRE3SIM_URL"


# ---------------- sources, the binary and the library -----------------

def source() -> tuple[Path, dict]:
    """A checkout of libre3sim: TH_LIBRE3SIM_DIR, else TH_LIBRE3SIM_REPO at TH_LIBRE3SIM_REF under build/."""
    return S.source(SIM, PREFIX, "libre3sim-src")


def prepare(*, library: bool = True) -> dict:
    """libre3sim's binary and its ImpossiBLE library, built if need be. A run does this before its app build, so a
    sensor that cannot be built ends the run in a minute. The result is `start`'s `reuse`."""
    return S.prepare(SIM, PREFIX, source, library=library)


# ---------------- the app's source: what the sensor needs of it -----------------

def check_source(src: Path, app_name: str = "the app") -> None:
    """Fails before a build whose LibreLoop could not reach the simulated sensor."""
    if CONFIG.bool("TH_LIBRE3_ASSUME_SUPPORTED"):
        return
    if S.supported(Path(src) / SUPPORT_SOURCE, SUPPORT_TOKEN):
        return
    what = (f"the LibreLoop in {src} has no libre3sim support (no {SUPPORT_TOKEN} in {SUPPORT_SOURCE})"
            if (Path(src) / "LibreLoop" / "LibreLoop").is_dir() else f"{src} has no LibreLoop submodule")
    raise HarnessError(f"--cgm libre3: {what}, so {app_name} could never pair the simulated sensor. Trio dev pins a "
                       "LibreLoop that can (LoopKit/LibreLoop main): use such a branch or --submodule LibreLoop@main. "
                       "TH_LIBRE3_ASSUME_SUPPORTED=1 skips this check")


# ---------------- the process -----------------

def record() -> dict | None:
    """The sensor this checkout was given (runs/.tmp/libre3.json), running or not."""
    try:
        return read_json(STATE_FILE) or None
    except ValueError:
        return None


def current() -> dict | None:
    """The running sensor's record, None when none runs."""
    return S.current(record())


def launch_env() -> dict[str, str]:
    """What the app needs in its environment to reach the sensor. Empty when this checkout has none."""
    state = record() or {}
    lib = state.get("dylib")
    if not lib or not Path(lib).exists():
        return {}
    return {"DYLD_INSERT_LIBRARIES": lib, "LIBRE3SIM_URL": state["api"], S.SOCKET_ENV: state["socket"]}


def socket_path(dylib: str | None) -> str:
    return S.socket_path(KIND, PREFIX, dylib)


def start(*, age: float = AGE_MINUTES, days: int = WEAR_DAYS, warmup: float = WARMUP_MINUTES, keep: bool = False,
          library: bool = True, startup_timeout: float = 30.0, reuse: dict | None = None) -> dict:
    """A sensor for the app to pair (any running one is stopped), worn for `age` minutes; 0 is one still in its
    applicator, which the app's scan starts. `keep` brings back the last sensor from its state file. `reuse`, from
    `prepare` or an earlier record, runs that binary and library without building them again."""
    check_sensor(age, days, warmup)
    S.refuse_other_provider(KIND)
    if keep and not SENSOR_STATE_FILE.exists():
        raise HarnessError("no earlier sensor to bring back; start a new one")
    if not S.ready(reuse, library):
        reuse = prepare(library=library)
    dylib = reuse.get("dylib") if library else ""
    stop()     # only now: a start that cannot go ahead leaves the running sensor alone
    sock = socket_path(dylib)
    api = S.free_address(sock, PREFIX)
    cmd = [reuse["binary"], "-socket", sock, "-api", api, "-state", str(SENSOR_STATE_FILE), "-keys", str(KEYS_FILE)]
    if not keep:
        cmd += ["-fresh", "-age", f"{age:g}m", "-days", str(days), "-warmup", f"{warmup:g}m"]
    state = S.launch(SIM, cmd, api=api, sock=sock, log_file=LOG_FILE, tail=_tail, dylib=dylib, reuse=reuse,
                     what="the earlier sensor" if keep else "a new sensor", startup_timeout=startup_timeout)
    write_json(STATE_FILE, state)
    return state


def check_sensor(age: float, days: int, warmup: float) -> None:
    if not 1 <= days <= 45 or warmup < 0 or not 0 <= age < days * 1440:
        raise HarnessError("a sensor is worn for 1 to 45 days, and its age is less than that")


def _tail(n: int = 30) -> str:
    return "\n".join(log_lines()[-n:])


def stop(save_to: Path | None = None) -> bool:
    """Stop the sensor and forget it for launches; with `save_to` (a run directory), first keep its status and log
    there. Its state file stays, for `start(keep=True)`. Returns whether one was running."""
    state = current()
    if save_to and (state or LOG_FILE.exists()):
        save(save_to)
    if state:
        S.quit_process(SIM, state)
    STATE_FILE.unlink(missing_ok=True)
    return bool(state)


def save(run_dir: Path) -> list[Path]:
    """The sensor's side of a run, into its directory: libre3/status.json and libre3/libre3sim.log."""
    return S.save(run_dir, KIND, SIM, status, log_lines())


def log_lines() -> list[str]:
    """libre3sim's log, without what a scan answered (the sensor's Bluetooth PIN, made up like the rest)."""
    return re.sub(r"(NFC [0-9a-f]{2}) [0-9a-f]* -> [0-9a-f]+", r"\1 answered", S.read_log(LOG_FILE)).splitlines()


# ---------------- the API -----------------

def _http(base: str, method: str, path: str, body=None, timeout: float = 30):
    return P._http(base, method, path, body, timeout, name=SIM)


def _not_running() -> HarnessError:
    return S.not_running(KIND, SIM, record())


def libre3_api(target: str, method: str, path: str, body=None):
    """One request to the running sensor (REMOTE: the daemon makes it for a sandboxed caller)."""
    state = current()
    if not state:
        raise _not_running()
    return _http(state["api"], method, path, body)


def libre3_new(target: str, age: float, days: int, warmup: float) -> dict:
    """A new sensor in place of this checkout's, on the same socket and API port, so the app needs no relaunch
    (REMOTE: one that has died is started again by the daemon, outside a caller's sandbox). Returns its status."""
    check_sensor(age, days, warmup)
    state = record()
    if not state:
        raise _not_running()
    if not current():
        start(age=age, days=days, warmup=warmup, reuse=state, library=bool(state.get("dylib")))
        return libre3_api(target, "GET", "/status")
    before = libre3_api(target, "GET", "/status").get("serial")
    libre3_api(target, "POST", "/new", {"wearDays": days, "warmupMinutes": warmup, "ageMinutes": age})
    deadline = time.time() + 20
    while time.time() < deadline:       # it answers, then re-executes itself as the new sensor
        time.sleep(0.4)
        try:
            now = libre3_api(target, "GET", "/status")
        except HarnessError:
            continue
        if now.get("serial") != before:
            return now
    raise HarnessError(f"libre3sim did not come back as a new sensor in 20 s:\n{_tail()}")


def _remote(method: str, *args):
    return P.remote(globals(), "th libre3", method, *args)


def _public(status: dict) -> dict:
    return {k: v for k, v in status.items() if k != "pin"}


def api(method: str, path: str, body=None) -> dict:
    """A request answered with the sensor's status (all of libre3sim's are, but `/new`)."""
    return _public(_remote("libre3_api", method, path, body))


def new_sensor(age: float = AGE_MINUTES, days: int = WEAR_DAYS, warmup: float = WARMUP_MINUTES) -> dict:
    return _public(_remote("libre3_new", age, days, warmup))


def status() -> dict:
    return api("GET", "/status")


def paired(s: dict) -> bool:
    """Whether an app has paired it: it has authorized one (`hasAuthKey`), which a scan alone does not do."""
    return bool(s.get("hasAuthKey"))


def wait_until_connected(timeout: float = 60) -> dict | None:
    """The status once the app has paired the sensor and is connected; None if that takes longer."""
    deadline = time.time() + timeout
    while True:
        s = status()
        if paired(s) and s.get("connected"):
            return s
        if time.time() > deadline:
            return None
        time.sleep(1)


def summary(s: dict | None = None) -> list[str]:
    """The sensor's state in a few lines, without its serial number (made up, but a report carries none)."""
    s = s or status()
    link = "connected" if s.get("connected") else "advertising" if s.get("advertising") else "not connected"
    if s.get("outOfRangeUntil"):
        link += f", out of range until {s['outOfRangeUntil']}"
    lines = [f"{NAME}: {'paired' if paired(s) else 'not paired yet'}; {link}"]
    if s.get("activated"):
        n, warmup = int(s.get("lifeCount") or 0), int(s.get("warmupMinutes") or 0)
        lines.append(f"worn for {n // 1440} d {n // 60 % 24} h {n % 60} min of {int(s.get('wearMinutes') or 0) // 1440} d "
                     f"(life count {n})" + (f"; warming up until minute {warmup}" if n < warmup else ""))
    else:
        lines.append("still in its applicator: the app's scan starts it, and an hour of warmup")
    mode = s.get("glucoseMode") or {}
    how = f"{mode.get('kind')} {mode.get('value', 0):g}"
    if mode.get("kind") == "sine":
        how += f" ±{mode.get('amplitude', 0):g} over {mode.get('periodMinutes', 0):g} min"
    lines.append(f"glucose: {s.get('glucose') or 'none'}{' mg/dL' if s.get('glucose') else ''} (model: {how})")
    if s.get("terminated"):
        lines.append(f"ENDED EARLY with error {s['terminated'].get('errorData')}: the app has to pair a new sensor")
    return lines
