"""g7sim, the Dexcom G7 emulator (https://github.com/LoopKit/g7sim), as Trio's CGM.

`--cgm g7` runs the app's G7SensorKit, in its direct mode (paired with the sensor's code, no Dexcom app), against a
simulated sensor on the iOS Simulator. harness/cgmsim.py has what it shares with the Libre 3's (harness/libre3.py):

  the sensor       LoopKit/g7sim, built with Go at a pinned commit (TH_G7CGM_REF) and started with `-transport
                   impossible`: the sensor's Bluetooth on a Unix socket, and an HTTP API that controls it.
  ImpossiBLE       g7sim's own pin and patches, plus one more (harness/patches/impossible-socket.patch, libre3sim's) so
                   that IMPOSSIBLE_SOCKET names the socket and each checkout's sensor has its own. TH_G7SIM_REPO/REF are
                   something else: where a pod's ImpossiBLE comes from.
  G7SensorKit      pairs for real in the Simulator when it finds ImpossiBLE's classes (G7PairingService's
                   `simulatorHasBluetooth`). Without them it walks through its pairing screens with a stand-in and never
                   talks to a sensor, so those screens prove nothing: `paired` asks the sensor.

A G7 makes a reading every 5 minutes, advertises for some seconds, and the app connects, collects it and is
disconnected again. So "not connected" between readings is normal, and a change shows at the next reading.

The Simulator has no camera: G7SensorKit's "Scan Applicator" always answers with one package, SCAN_CODE and SCAN_SERIAL,
and a sensor must have those for a scan to find it. `start` gives it those. `new` does too until the app has paired one;
after that a new sensor gets a code and serial of its own, as a real one has, because the app takes the same serial for
the sensor it already has. Its code then has to be typed ("Enter Code by Hand").

The state file holds the emulator's made-up keys. It stays in runs/.tmp; `save` puts the sensor's status, its log and its
readings into a run.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import cgmsim as S
from . import pod as P
from .config import CONFIG, REPO_ROOT
from .util import HarnessError, read_json, write_json

STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "g7.json"
LOG_FILE = REPO_ROOT / "runs" / ".tmp" / "g7.log"
SENSOR_STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "g7-state.json"      # its -state file: the sensor and 24 h of readings
SOCKET_PATCH = REPO_ROOT / "harness" / "patches" / "impossible-socket.patch"
KIND, NAME, SIM = "g7", "Dexcom G7", "g7sim"
CADENCE = "with a reading every 5 minutes"
PREFIX = "TH_G7CGM"                 # its settings (harness/config.py)
NOT_LOOP = "the harness does not drive G7SensorKit's setup in Loop"
REMOTE = {"g7_api", "g7_new", "g7_range"}
MODELS = {"g7": 10, "oneplus": 10, "stelo": 15}                        # model -> the days it is worn, by default
AGE_MINUTES, GRACE_MINUTES = 180, 12 * 60
SCAN_CODE, SCAN_SERIAL = "4321", 7810293746                            # G7PackageScannerView.simulatedPackage
PHONE = "2"                         # the phone's display slot in /status
SUPPORT_SOURCE = "G7SensorKit/G7SensorKit/Pairing/G7PairingService.swift"
SUPPORT_TOKEN = "CBSPeripheral"
# The algorithm states worth a name (G7SensorKit's AlgorithmState); all but ok come without glucose
STATES = {"ok": 6, "stopped": 1, "warmup": 2, "noise": 3, "needs-calibration": 7, "session-expired": 15, "issue": 18,
          "expired": 24, "failed": 25, "ended": 26}
ENDS = ("failed", "expired", "ended")                                  # those that end a sensor
STATE_NAMES = {v: k for k, v in STATES.items()}
# What the log has for each message sent to the app: "<address> control -> 4e00...". Most of it, and only for `log --raw`.
TRAFFIC = re.compile(r" (?:auth|control|backfill|cert) -> [0-9a-f]*$")


# ---------------- sources, the binary, the library and the app's source -----------------

def source() -> tuple[Path, dict]:
    """A checkout of g7sim: TH_G7CGM_DIR, else TH_G7CGM_REPO at TH_G7CGM_REF under build/ (apart from a pod's)."""
    return S.source(SIM, PREFIX, "g7sim-sensor-src")


def prepare(*, library: bool = True) -> dict:
    """g7sim's binary and its ImpossiBLE library, built if need be, before a run's app build. `start`'s `reuse`."""
    return S.prepare(SIM, PREFIX, source, library=library, socket_patch=SOCKET_PATCH)


def check_source(src: Path, app_name: str = "the app") -> None:
    """Fails before a build whose G7SensorKit would only pretend to pair."""
    if CONFIG.bool("TH_G7_ASSUME_SUPPORTED") or S.supported(Path(src) / SUPPORT_SOURCE, SUPPORT_TOKEN):
        return
    what = (f"the G7SensorKit in {src} pairs with a stand-in in the Simulator (no {SUPPORT_TOKEN} in {SUPPORT_SOURCE})"
            if (Path(src) / "G7SensorKit" / "G7SensorKit").is_dir() else f"{src} has no G7SensorKit submodule")
    raise HarnessError(f"--cgm g7: {what}, so {app_name} would never talk to the simulated sensor. nightscout/Trio's "
                       "dev and feat/tandem pin a G7SensorKit that does: use such a branch or --submodule G7SensorKit@<branch>. "
                       "TH_G7_ASSUME_SUPPORTED=1 skips this check")


# ---------------- the process -----------------

def record() -> dict | None:
    """The sensor this checkout was given (runs/.tmp/g7.json), running or not."""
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
    return {"DYLD_INSERT_LIBRARIES": lib, S.SOCKET_ENV: state["socket"]} if lib and Path(lib).exists() else {}


def socket_path(dylib: str | None) -> str:
    return S.socket_path(KIND, PREFIX, dylib)


def check_sensor(age: float, days: int | None, warmup: float | None, model: str) -> int:
    """The days the sensor is worn (the model's own when None), once the rest makes sense for it."""
    if model not in MODELS:
        raise HarnessError(f"model {model!r}: {', '.join(MODELS)}")
    days = days or MODELS[model]
    if days not in (10, 15):
        raise HarnessError("a G7 is worn for 10 or 15 days")
    if not 0 <= age or (warmup is not None and not 0 <= warmup <= 1092):
        raise HarnessError("a sensor's age is 0 or more, and its warmup 0 to 1092 minutes")
    return days


def start(*, age: float = AGE_MINUTES, days: int | None = None, warmup: float | None = None, model: str = "g7",
          keep: bool = False, library: bool = True, startup_timeout: float = 30.0, reuse: dict | None = None) -> dict:
    """A sensor for the app to pair (any running one is stopped), inserted `age` minutes ago, with the code and serial
    the app's scan finds. `keep` brings back the last sensor from its state file. `reuse`, from `prepare` or an earlier
    record, runs that binary and library without building them again."""
    days = check_sensor(age, days, warmup, model)
    S.refuse_other_provider(KIND)
    if keep and not SENSOR_STATE_FILE.exists():
        raise HarnessError("no earlier sensor to bring back; start a new one")
    if not S.ready(reuse, library):
        reuse = prepare(library=library)
    dylib = reuse.get("dylib") if library else ""
    stop()     # only now: a start that cannot go ahead leaves the running sensor alone
    sock = socket_path(dylib)
    api = S.free_address(sock, PREFIX)
    cmd = [reuse["binary"], "-transport", "impossible", "-socket", sock, "-api", api, "-state", str(SENSOR_STATE_FILE)]
    if not keep:
        cmd += ["-fresh", "-code", SCAN_CODE, "-serial", str(SCAN_SERIAL), "-model", model, "-days", str(days),
                "-age", f"{age:g}m"]
        cmd += ["-warmup", f"{warmup:g}m"] if warmup is not None else []
    state = S.launch(SIM, cmd, api=api, sock=sock, log_file=LOG_FILE, tail=_tail, dylib=dylib, reuse=reuse,
                     what="the earlier sensor" if keep else "a new sensor", startup_timeout=startup_timeout)
    write_json(STATE_FILE, state)
    return state


def _tail(n: int = 30) -> str:
    return "\n".join(log_lines()[-n:])


def stop(save_to: Path | None = None) -> bool:
    """Stop the sensor and forget it for launches; with `save_to` (a run directory), first keep its side of the run.
    Its state file stays, for `start(keep=True)`. Returns whether one was running."""
    state = current()
    if save_to and (state or LOG_FILE.exists()):
        save(save_to)
    if state:
        _cancel_return(state)
        S.quit_process(SIM, state)
    STATE_FILE.unlink(missing_ok=True)
    return bool(state)


def save(run_dir: Path) -> list[Path]:
    """The sensor's side of a run: g7/status.json, g7/g7sim.log (all of it) and g7/readings.txt."""
    written = S.save(run_dir, KIND, SIM, status, log_lines(raw=True))
    if rows := readings():
        path = Path(run_dir) / KIND / "readings.txt"
        path.write_text("\n".join(reading_lines(rows)) + "\n")
        written.append(path)
    return written


def log_lines(raw: bool = False) -> list[str]:
    """g7sim's log; without the bytes of each message to the app unless `raw`."""
    lines = S.read_log(LOG_FILE).splitlines()
    return lines if raw else [l for l in lines if not TRAFFIC.search(l)]


# ---------------- the readings, and which the app has -----------------

def _time(text: str) -> datetime:
    """Go's RFC 3339 time, which has up to nine decimals, in UTC."""
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", text)).astimezone(timezone.utc)


def _utc(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def readings() -> list[dict]:
    """This sensor's readings, oldest first (g7sim keeps 24 hours): index, time, glucose, state, and how the app got it:
    "live" (collected in its window), "backfill", or "" (not yet, or before this log began)."""
    try:
        sensor = read_json(SENSOR_STATE_FILE) or {}
        activated = _time(sensor["activation"])
    except (ValueError, KeyError):
        return []
    live, filled = set(), []
    for line in S.read_log(LOG_FILE).splitlines():
        if "restarting as the new sensor" in line:
            live, filled = set(), []
        elif m := re.search(r" control -> 4e00([0-9a-f]{12})", line):       # sensor time (4 bytes), index (2), ...
            live.add(int.from_bytes(bytes.fromhex(m.group(1))[4:6], "little"))
        elif m := re.search(r"backfilled \d+ readings \((\d+)\.\.(\d+)\)", line):
            filled.append((int(m.group(1)), int(m.group(2))))
    return [{"index": r["index"], "time": _utc(activated + timedelta(seconds=r["time"])), "glucose": r.get("glucose"),
             "state": STATE_NAMES.get(r["state"], str(r["state"])),
             "app": "live" if r["index"] in live else "backfill" if any(a <= r["time"] <= b for a, b in filled) else ""}
            for r in sensor.get("readings") or []]


def reading_lines(rows: list[dict]) -> list[str]:
    return ["index  time (UTC)            mg/dL  state     the app got it"] + [
        f"{r['index']:>5}  {r['time']}  {r['glucose'] if r['glucose'] is not None else '-':>5}  {r['state']:<8}  "
        f"{r['app'] or '-'}" for r in rows]


# ---------------- the API -----------------

def _http(base: str, method: str, path: str, body=None, timeout: float = 30):
    return P._http(base, method, path, body, timeout, name=SIM)


def g7_api(target: str, method: str, path: str, body=None):
    """One request to the running sensor (REMOTE: the daemon makes it for a sandboxed caller)."""
    state = current()
    if not state:
        raise S.not_running(KIND, SIM, record())
    got = _http(state["api"], method, path, body)
    if isinstance(got, dict) and got.get("stopped") and state.get("back_at"):
        got["outOfRangeUntil"] = state["back_at"]
    return got


def g7_new(target: str, age: float, days: int | None, warmup: float | None, model: str) -> dict:
    """A new sensor in place of this checkout's, on the same socket and API port, so the app needs no relaunch (REMOTE:
    one that has died is started again by the daemon, outside a caller's sandbox). Returns its status."""
    days = check_sensor(age, days, warmup, model)
    state = record()
    if not state:
        raise S.not_running(KIND, SIM, None)
    if not current():
        start(age=age, days=days, warmup=warmup, model=model, reuse=state, library=bool(state.get("dylib")))
        return g7_api(target, "GET", "/status")
    before = g7_api(target, "GET", "/status")
    body = {"model": model, "days": days, "ageMinutes": age}
    if warmup is not None:
        body["warmupMinutes"] = warmup
    if not (before.get("slots") or {}).get(PHONE) and before.get("serial") == SCAN_SERIAL:
        body.update(code=SCAN_CODE, serial=SCAN_SERIAL)     # the app has none yet: one its scan finds
    _cancel_return(state)
    g7_api(target, "POST", "/new", body)
    deadline = time.time() + 20
    while time.time() < deadline:       # it answers, then re-executes itself as the new sensor
        time.sleep(0.4)
        try:
            now = g7_api(target, "GET", "/status")
        except HarnessError:
            continue
        if now.get("activation") != before.get("activation"):
            return now
    raise HarnessError(f"g7sim did not come back as a new sensor in 20 s:\n{_tail()}")


def g7_range(target: str, minutes: float) -> dict:
    """Off the air for some minutes, or back at once with 0 (REMOTE). g7sim only switches it off and on, so a small
    process of its own (`_return`) switches it on again."""
    state = current()
    if not state:
        raise S.not_running(KIND, SIM, record())
    _cancel_return(state)
    g7_api(target, "POST", "/stop", {"stopped": minutes > 0})
    if minutes > 0:
        proc = subprocess.Popen([sys.executable, "-m", "harness.g7", state["api"], str(minutes * 60)], cwd=str(REPO_ROOT),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        P._STARTED[proc.pid] = proc
        state.update(back_pid=proc.pid, back_at=_utc(datetime.now(timezone.utc) + timedelta(minutes=minutes)))
        write_json(STATE_FILE, state)
    return g7_api(target, "GET", "/status")


def _cancel_return(state: dict) -> None:
    from .faketandem import _alive
    pid, until = state.pop("back_pid", None), state.pop("back_at", None)
    if until:
        write_json(STATE_FILE, state)
        if until > _utc(datetime.now(timezone.utc)) and _alive(pid):     # later, the pid may be another process's
            P._kill(pid)


def _return(api: str, seconds: float) -> None:
    """The process `g7_range` leaves behind: puts the sensor back on the air."""
    time.sleep(seconds)
    _http(api, "POST", "/stop", {"stopped": False})


def _remote(method: str, *args):
    return P.remote(globals(), "th g7", method, *args)


def api(method: str, path: str, body=None) -> dict:
    """A request answered with the sensor's status (all of g7sim's are, but `/new`)."""
    return _remote("g7_api", method, path, body)


def new_sensor(age: float = AGE_MINUTES, days: int | None = None, warmup: float | None = None, model: str = "g7") -> dict:
    return _remote("g7_new", age, days, warmup, model)


def out_of_range(minutes: float) -> dict:
    return _remote("g7_range", minutes)


def status() -> dict:
    return api("GET", "/status")


def set_state(name: str) -> dict:
    """The algorithm state of the next readings, the glucose model unchanged; "ok" is the ordinary one."""
    mode = {k: v for k, v in (status().get("glucoseMode") or {}).items() if k != "algorithmState"}
    return api("POST", "/glucose", mode if name == "ok" else {**mode, "algorithmState": STATES[name]})


# ---------------- what it says of itself -----------------

def _collected(s: dict) -> datetime | None:
    """The time of the last reading the phone collected."""
    seen = ((s.get("slots") or {}).get(PHONE) or {}).get("lastSeen") or ""
    return _time(seen) if seen and not seen.startswith("0001-") else None     # Go's zero time: none yet


def paired(s: dict) -> bool:
    """Whether the app has authenticated, bonded and collected a reading. The first two alone are not enough: a key
    whose bond failed gets no glucose."""
    return bool(_collected(s)) and bool(((s.get("slots") or {}).get(PHONE) or {}).get("bonded"))


def scannable(s: dict) -> bool:
    """Whether the app's "Scan Applicator" finds it; else its code is typed."""
    return s.get("serial") == SCAN_SERIAL and s.get("code") == SCAN_CODE


def wait_until_connected(timeout: float = 340) -> dict | None:
    """The status once the app has collected a reading; None if that takes longer than a reading's interval. The first
    comes with the pairing itself, on the same connection."""
    deadline = time.time() + timeout
    while True:
        s = status()
        if paired(s):
            return s
        if time.time() > deadline:
            return None
        time.sleep(2)


def summary(s: dict | None = None, now: datetime | None = None) -> list[str]:
    """The sensor's state in a few lines, without its serial number (made up, but a report carries none)."""
    s, now = s or status(), now or datetime.now(timezone.utc)
    slot, last = (s.get("slots") or {}).get(PHONE), _collected(s)
    if not slot:
        lines = [f"{NAME}: not paired yet; its code is {s.get('code')}"
                 + (" (\"Scan Applicator\" finds it)" if scannable(s) else ": type it, a scan finds only the first sensor")]
    elif not last:
        lines = [f"{NAME}: the app has a key but has collected no reading yet"]
    else:
        missed = int(slot.get("misses") or 0)
        lines = [f"{NAME}: paired; the app collected the reading of {last:%H:%M:%S}Z"
                 + (f" and missed {missed} since" if missed else "")]
    if slot and not slot.get("bonded"):
        lines.append("no Bluetooth bond with the app: it gets no glucose until it bonds again")
    if s.get("stopped"):
        lines.append("off the air (out of range)" + (f" until {s['outOfRangeUntil']}" if s.get("outOfRangeUntil") else ""))
    elif (s.get("window") or {}).get("openLinks"):
        lines.append("connected now")
    if s.get("activation"):
        age = (now - _time(s["activation"])).total_seconds() / 60
        n, life, warmup = int(age), float(s.get("lifetimeHours") or 240) * 60, float(s.get("warmupMinutes") or 0)
        stage = (f"; warming up until minute {warmup:g}" if age < warmup else "" if age < life else
                 "; past its lifetime, in the 12 h grace period" if age < life + GRACE_MINUTES else "; its session is over")
        lines.append(f"inserted {n // 1440} d {n // 60 % 24} h {n % 60} min ago, for {life / 1440:g} days{stage}")
    mode, latest = s.get("glucoseMode") or {}, s.get("latest") or {}
    how = f"{mode.get('kind')} {mode.get('value', 0):g}"
    if mode.get("kind") == "sine":
        how += f" ±{mode.get('amplitude', 0):g} over {mode.get('periodMinutes', 0):g} min"
    value = f"{latest['glucose']} mg/dL" if latest.get("glucose") else "none"
    lines.append(f"latest reading: {value} (model: {how})")
    if state := mode.get("algorithmState"):
        lines.append(f"its readings report the state {STATE_NAMES.get(state, state)} ({state}), without glucose")
    if s.get("bondMode", "off") != "off":
        lines.append(f"the phone's answer to a Bluetooth pairing request: {s['bondMode']}")
    if s.get("lockedUntil"):
        lines.append(f"refusing connections until {_utc(_time(s['lockedUntil']))} (four failed authentications in a row)")
    return lines


if __name__ == "__main__":     # python -m harness.g7 <API> <seconds>: g7_range's return
    _return(sys.argv[1], float(sys.argv[2]))
