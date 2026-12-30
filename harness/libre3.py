"""libre3sim, the FreeStyle Libre 3 emulator (https://github.com/LoopKit/libre3sim), as Trio's CGM.

`--cgm libre3` runs the app's LibreLoop against a simulated sensor on the iOS Simulator, the way `--pump pod-*` runs
OmnipodKit against a simulated pod (harness/pod.py, whose ImpossiBLE build, process and daemon helpers this uses):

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

import json
import re
import subprocess
import time
from pathlib import Path

from . import pod as P
from .config import CONFIG, REPO_ROOT, daemon_socket
from .util import HarnessError, log, read_json, run, which, write_json

STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3.json"
LOG_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3.log"
SENSOR_STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3-state.json"      # its -state file
KEYS_FILE = REPO_ROOT / "runs" / ".tmp" / "libre3-keys.json"               # its -keys file, kept across sensors
NAME = "FreeStyle Libre 3"
REMOTE = {"libre3_api", "libre3_new"}
AGE_MINUTES, WEAR_DAYS, WARMUP_MINUTES = 180, 14, 60
GLUCOSE_RANGE = (40, 400)           # what the sensor reports; libre3sim clamps to it
ENDS = {"terminated": 6, "replace": 8, "insertion-failure": 3}             # POST /terminate's errorData
SUPPORT_SOURCE = "LibreLoop/LibreLoop/Pairing/LibreLoopSimulator.swift"
SUPPORT_TOKEN = "LIBRE3SIM_URL"
SOCKET_ENV = "IMPOSSIBLE_SOCKET"


# ---------------- sources, the binary and the library -----------------

def source() -> tuple[Path, dict]:
    """A checkout of libre3sim: TH_LIBRE3SIM_DIR, else TH_LIBRE3SIM_REPO at TH_LIBRE3SIM_REF under build/."""
    if CONFIG.get("TH_LIBRE3SIM_DIR"):
        src = Path(CONFIG.get("TH_LIBRE3SIM_DIR")).expanduser().resolve()
        if not (src / "go.mod").exists():
            raise HarnessError(f"TH_LIBRE3SIM_DIR={src} is not a libre3sim checkout")
        return src, {"source": str(src), "sha": P._sha(src)}
    repo, ref = CONFIG.get("TH_LIBRE3SIM_REPO"), CONFIG.get("TH_LIBRE3SIM_REF")
    src = P._checkout("libre3sim-src", repo, ref)
    return src, {"source": repo if "://" in repo else f"https://github.com/{repo}.git", "ref": ref, "sha": P._sha(src)}


def prepare(*, library: bool = True) -> dict:
    """libre3sim's binary and its ImpossiBLE library, built if need be. A run does this before its app build, so a
    sensor that cannot be built ends the run in a minute. The result is `start`'s `reuse`."""
    own = CONFIG.get("TH_LIBRE3SIM_BIN")
    dylib = library and CONFIG.get("TH_IMPOSSIBLE_DYLIB")
    src, info = source() if not own or (library and not dylib) else (None, {})
    if own:
        path, info = Path(own).expanduser(), {"source": own}
        if not path.exists():
            raise HarnessError(f"TH_LIBRE3SIM_BIN={path} does not exist")
    else:
        if not which("go"):
            raise HarnessError("libre3sim is built from source and Go is not installed (brew install go), or set "
                               "TH_LIBRE3SIM_BIN")
        path = CONFIG.build_dir / "libre3sim-bin" / "libre3sim"
        path.parent.mkdir(parents=True, exist_ok=True)
        log(f"building libre3sim {info.get('sha') or ''} from {src}")
        run(["go", "build", "-o", str(path), "."], cwd=src, timeout=900, quiet=True)
    out = {"binary": str(path), **info}
    if dylib:
        out["dylib"] = str(P.impossible_dylib())       # TH_IMPOSSIBLE_DYLIB, checked
    elif library:
        out["dylib"] = str(P.build_impossible(src, "libre3sim", CONFIG.build_dir / "impossible-libre3sim"))
    return out


# ---------------- the app's source: what the sensor needs of it -----------------

def check_source(src: Path, app_name: str = "the app") -> None:
    """Fails before a build whose LibreLoop could not reach the simulated sensor."""
    if CONFIG.bool("TH_LIBRE3_ASSUME_SUPPORTED"):
        return
    path = Path(src) / SUPPORT_SOURCE
    if path.is_file() and SUPPORT_TOKEN in path.read_text(errors="replace"):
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
    from .faketandem import _alive
    state = record()
    return state if state and _alive(state.get("pid")) else None


def launch_env() -> dict[str, str]:
    """What the app needs in its environment to reach the sensor. Empty when this checkout has none."""
    state = record() or {}
    lib = state.get("dylib")
    if not lib or not Path(lib).exists():
        return {}
    return {"DYLD_INSERT_LIBRARIES": lib, "LIBRE3SIM_URL": state["api"], SOCKET_ENV: state["socket"]}


def socket_path(dylib: str | None) -> str:
    """The socket the sensor is served on: this checkout's own, beside the harness daemons'. A library without
    libre3sim's patch (TH_IMPOSSIBLE_DYLIB) knows only ImpossiBLE's one path."""
    if CONFIG.get("TH_LIBRE3SIM_SOCKET"):
        return CONFIG.get("TH_LIBRE3SIM_SOCKET")
    if dylib and SOCKET_ENV.encode() not in Path(dylib).read_bytes():
        return P.DEFAULT_SOCKET
    from .daemon import _socket_dir
    _socket_dir()
    return str(daemon_socket("libre3"))


def start(*, age: float = AGE_MINUTES, days: int = WEAR_DAYS, warmup: float = WARMUP_MINUTES, keep: bool = False,
          library: bool = True, startup_timeout: float = 30.0, reuse: dict | None = None) -> dict:
    """A sensor for the app to pair (any running one is stopped), worn for `age` minutes; 0 is one still in its
    applicator, which the app's scan starts. `keep` brings back the last sensor from its state file. `reuse`, from
    `prepare` or an earlier record, runs that binary and library without building them again."""
    from .faketandem import _free_port
    check_sensor(age, days, warmup)
    if P.record():
        raise HarnessError("a pod is set up in this checkout, and an app can reach one ImpossiBLE provider only: "
                           "`th pod stop` first")
    if keep and not SENSOR_STATE_FILE.exists():
        raise HarnessError("no earlier sensor to bring back; start a new one")
    reuse = reuse or {}
    if not Path(reuse.get("binary") or "/nonexistent").exists() or \
            (library and not Path(reuse.get("dylib") or "/nonexistent").exists()):
        reuse = prepare(library=library)
    dylib = reuse.get("dylib") if library else ""
    stop()     # only now: a start that cannot go ahead leaves the running sensor alone
    sock = socket_path(dylib)
    if P._socket_served(sock):
        raise HarnessError(f"{sock} is served by another ImpossiBLE provider: quit it first, or set "
                           "TH_LIBRE3SIM_SOCKET")
    api = f"{P.HOST}:{_free_port()}"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cmd = [reuse["binary"], "-socket", sock, "-api", api, "-state", str(SENSOR_STATE_FILE), "-keys", str(KEYS_FILE)]
    if not keep:
        cmd += ["-fresh", "-age", f"{age:g}m", "-days", str(days), "-warmup", f"{warmup:g}m"]
    log(f"starting libre3sim ({'the earlier sensor' if keep else 'a new sensor'}): socket {sock}, API http://{api}, "
        f"log {LOG_FILE}")
    with open(LOG_FILE, "w") as fh:
        # its own session, so it outlives this command. `POST /new` re-executes it under the same pid.
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=str(LOG_FILE.parent), start_new_session=True)
    P._STARTED[proc.pid] = proc
    state = {"pid": proc.pid, "api": f"http://{api}", "socket": sock, "log": str(LOG_FILE), "dylib": dylib or "",
             **{k: reuse[k] for k in ("binary", "source", "ref", "sha") if reuse.get(k)},
             "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    deadline = time.time() + startup_timeout
    while True:
        if proc.poll() is not None:
            raise HarnessError(f"libre3sim did not stay up ({proc.returncode}):\n{_tail()}")
        try:
            _http(state["api"], "GET", "/status", timeout=2)
            break
        except HarnessError:
            if time.time() > deadline:
                P._kill(proc.pid)
                raise HarnessError(f"libre3sim's API did not come up in {startup_timeout:.0f}s:\n{_tail()}")
            time.sleep(0.2)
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
        P._kill(state["pid"])
        log(f"stopped libre3sim (pid {state['pid']})")
        if not P._socket_served(state["socket"]):
            Path(state["socket"]).unlink(missing_ok=True)
    STATE_FILE.unlink(missing_ok=True)
    return bool(state)


def save(run_dir: Path) -> list[Path]:
    """The sensor's side of a run, into its directory: libre3/status.json and libre3/libre3sim.log."""
    out = Path(run_dir) / "libre3"
    out.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        (out / "status.json").write_text(json.dumps(status(), indent=2))
        written.append(out / "status.json")
    except HarnessError as e:
        log(f"libre3sim status not saved: {e}")
    if LOG_FILE.exists():
        (out / "libre3sim.log").write_text("\n".join(log_lines()) + "\n")
        written.append(out / "libre3sim.log")
    return written


def log_lines() -> list[str]:
    """libre3sim's log, without what a scan answered (the sensor's Bluetooth PIN, made up like the rest)."""
    try:
        text = LOG_FILE.read_text(errors="replace")
    except OSError:
        return []
    return re.sub(r"(NFC [0-9a-f]{2}) [0-9a-f]* -> [0-9a-f]+", r"\1 answered", text).splitlines()


# ---------------- the API -----------------

def _http(base: str, method: str, path: str, body=None, timeout: float = 30):
    return P._http(base, method, path, body, timeout, name="libre3sim")


def _not_running() -> HarnessError:
    if record():
        return HarnessError("libre3sim is not running any more (see `th libre3 log`): `th libre3 new` starts a new "
                            "sensor")
    return HarnessError("no libre3sim is running (`th libre3 start`, or trio-test-e2e --cgm libre3)")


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


def agent_notes(run_dir: Path) -> str:
    """The CI / web UI agent's instructions for a run's simulated sensor (ci/agent-libre3.md); empty without one."""
    cgm = run_cgm(run_dir)
    if cgm.get("kind") != "libre3":
        return ""
    state = ("trio-test-e2e has paired the sensor through the app's own screens; those screenshots are in the run."
             if cgm.get("paired") else
             "The sensor has **not** been paired yet: pair it first, as under \"Pairing a sensor\".")
    return "\n" + (REPO_ROOT / "ci" / "agent-libre3.md").read_text().replace("{state}", state)


def run_cgm(run_dir: Path) -> dict:
    """run.json's `cgm`: {"kind": "libre3", "paired": bool, ...}, {} for the simulated CGM."""
    try:
        return json.loads((Path(run_dir) / "run.json").read_text()).get("cgm") or {}
    except (OSError, ValueError):
        return {}


def smoke_note(run_dir: Path) -> str:
    """How the agent's prompt names the run's CGM."""
    return (f"{NAME} on libre3sim (" + ("paired and connected" if run_cgm(run_dir).get("paired")
                                        else "not paired yet: you pair it in the app") + "; see below)")
