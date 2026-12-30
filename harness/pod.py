"""pod, the Omnipod emulator (https://github.com/LoopKit/pod), as the app's pump: an Omnipod DASH or an Omnipod 5.

`--pump pod-dash` / `--pump pod-o5` run the app's OmnipodKit against a simulated pod on the iOS Simulator. Three pieces:

  the pod          LoopKit/pod, built with Go and started with `-transport impossible`: it serves the pod on a Unix
                   socket instead of a Bluetooth adapter, and a control panel with a JSON API (`GET /status`,
                   `POST /command`) on a loopback port.
  ImpossiBLE       https://github.com/mickeyl/ImpossiBLE: CoreBluetooth shims that speak to that socket. Built here as
                   a dylib (the release LoopKit/g7sim pins, with g7sim's patches) and injected into the app at launch
                   with DYLD_INSERT_LIBRARIES; the app itself is an ordinary simulator build.
  OmnipodKit       mocks pod commands in the Simulator unless it finds ImpossiBLE's classes (`OmniPumpManager.mocksPod`
                   looks for CBSPeripheral), and then pairs, primes and runs the pod as it would a real one. Trio dev
                   and LoopWorkspace next-dev pin an OmnipodKit that does; `check_source` refuses a checkout that
                   does not.

An Omnipod 5 pairing also needs a controller signing key and certificate chain, which a phone downloads through App
Attest and the Simulator cannot. pod's `cmd/o5keypair` makes a self-signed set as a Swift file that OmnipodKit finds
when it is compiled in, so a `--pump pod-o5` build has OmnipodKit/OmnipodKit/O5Data.swift written into the checkout for
the length of the build (`o5_registration`) and removed again: it pairs with the simulated pod and nothing else, and
must never reach a phone build.

One pod runs per checkout, in the background under a small supervisor (`supervise`), so it outlives the command that
started it. Its record is runs/.tmp/pod.json, and while that exists every simulator launch (`SimulatorDriver.launch`)
injects ImpossiBLE. An app started any other way (a tap on its icon) has no ImpossiBLE and mocks the pod instead. The
supervisor does what the pod's own run.sh does and one thing more: a pod that exits with an error is started again with
its state (the same pod), and a pod that was deactivated in the app, which exits cleanly, is replaced by a new,
unpaired one of the same type, so a pod change in the app finds a pod to pair.

The pod's API is reached with `th pod ...`, through the sim daemon when one runs: the agent's sandbox has no network.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import CONFIG, REPO_ROOT
from .util import HarnessError, log, read_json, run, which, write_json

STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "pod.json"
LOG_FILE = REPO_ROOT / "runs" / ".tmp" / "pod.log"
POD_STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "pod-state.toml"     # the pod's own state (its -state file)
HOST = "127.0.0.1"
MODES = {"dash": "Omnipod DASH", "o5": "Omnipod 5"}                # pod's -mode -> OmnipodKit's name for the pod type
PUMPS = {"pod-dash": "dash", "pod-o5": "o5"}                       # --pump values
DEFAULT_SOCKET = "/tmp/impossible.sock"                            # the one path ImpossiBLE's library connects to
REMOTE = {"pod_api", "pod_new"}
MARK = "[th pod]"                                                  # the supervisor's own lines in the pod's log
# The pod's alert slots, as its control panel and OmnipodKit's AlertSlot name them; bit n of the mask is slot n.
ALERT_SLOTS = ("auto-off", "unused", "shutdown-imminent", "expiration-reminder", "low-reservoir", "suspended-reminder",
               "suspend-expired", "expired")
# Fault codes worth a name. Any other is given as a number (the pod's control panel lists them all).
FAULTS = {"occlusion": 0x14, "empty-reservoir": 0x18, "expired": 0x1C, "reset": 0x34}
FAULT_NAMES = {0x14: "occlusion", 0x18: "empty reservoir", 0x1C: "pod expired (80 h)", 0x34: "reset from unknown cause"}
PROGRESS_DONE = {8, 9}     # PodProgress of a pod that is delivering: running, above 50 U (8) or at or below it (9)
# ImpossiBLE as g7sim's simulator/build-impossible.sh pins it, for when that script cannot be read.
IMPOSSIBLE_PIN = ("https://github.com/mickeyl/ImpossiBLE", "58fe38d")
O5_MARKER = "// trio-test-harness: simulator-only Omnipod 5 registration data, written for one build and removed after it."
SUPPORT_SOURCE = "OmnipodKit/OmnipodKit/PumpManager/OmniPumpManager.swift"
SUPPORT_TOKEN = "CBSPeripheral"


def mode_of(pump: str | None) -> str | None:
    """dash or o5 for a pod pump (`--pump pod-dash|pod-o5`), None for any other."""
    return PUMPS.get(pump or "")


# ---------------- sources and the binary -----------------

def _git(args: list[str], cwd: Path, **kw):
    from .faketandem import _git as git
    return git(args, cwd, **kw)


def _checkout(name: str, repo: str, ref: str) -> Path:
    """build/<name>: `repo` (owner/name or a URL) at `ref`, a branch or tag, fetched shallow."""
    src = CONFIG.build_dir / name
    url = repo if "://" in repo else f"https://github.com/{repo}.git"
    if not (src / ".git").exists():
        src.mkdir(parents=True, exist_ok=True)
        _git(["init", "--quiet"], src)
    log(f"fetching {name} {ref} from {url}")
    _git(["fetch", "--quiet", "--depth", "1", url, ref], src, timeout=900)
    _git(["checkout", "--quiet", "--force", "--detach", "FETCH_HEAD"], src)
    return src


def _sha(src: Path) -> str:
    return run(["git", "rev-parse", "--short=10", "HEAD"], cwd=src, check=False, quiet=True).stdout.strip()


def source(ref: str | None = None) -> tuple[Path, dict]:
    """A checkout of pod: TH_POD_DIR, else TH_POD_REPO at `ref` (TH_POD_REF, main) under build/."""
    if CONFIG.get("TH_POD_DIR"):
        src = Path(CONFIG.get("TH_POD_DIR")).expanduser().resolve()
        if not (src / "go.mod").exists():
            raise HarnessError(f"TH_POD_DIR={src} is not a pod checkout")
        return src, {"source": str(src), "sha": _sha(src)}
    ref = ref or CONFIG.get("TH_POD_REF") or "main"
    repo = CONFIG.get("TH_POD_REPO") or "LoopKit/pod"
    src = _checkout("pod-src", repo, ref)
    return src, {"source": f"https://github.com/{repo}.git" if "://" not in repo else repo, "ref": ref, "sha": _sha(src)}


def binary(ref: str | None = None) -> tuple[Path, dict]:
    """pod to run: TH_POD_BIN, else built with Go from `source(ref)`."""
    if CONFIG.get("TH_POD_BIN"):
        path = Path(CONFIG.get("TH_POD_BIN")).expanduser()
        if not path.exists():
            raise HarnessError(f"TH_POD_BIN={path} does not exist")
        return path, {"source": str(path)}
    if not which("go"):
        raise HarnessError("pod is built from source and Go is not installed (brew install go), or set TH_POD_BIN")
    src, info = source(ref)
    out = CONFIG.build_dir / "pod-bin" / "pod"
    out.parent.mkdir(parents=True, exist_ok=True)
    log(f"building pod {info.get('sha') or ''} from {src}")
    run(["go", "build", "-o", str(out), "."], cwd=src, timeout=900, quiet=True)
    return out, info


# ---------------- ImpossiBLE, the library the app is launched with -----------------

def impossible_pin(script: str) -> tuple[str, str]:
    """The ImpossiBLE repository and commit g7sim's build-impossible.sh names (its `repo=` and `commit=` lines)."""
    repo = re.search(r"^repo=(\S+)\s*$", script, re.M)
    commit = re.search(r"^commit=([0-9a-fA-F]{7,40})\s*$", script, re.M)
    if not repo or not commit:
        return IMPOSSIBLE_PIN
    return repo.group(1), commit.group(1)


def impossible_dylib() -> Path:
    """libImpossiBLE.dylib for the iOS Simulator: TH_IMPOSSIBLE_DYLIB, else built as g7sim's
    simulator/build-impossible.sh builds it (the ImpossiBLE commit it pins, with its patches, which fix where
    ImpossiBLE behaves unlike CoreBluetooth in ways Loop's device drivers trip on), for both simulator architectures:
    that script builds arm64 alone, and an Intel Mac's simulator runs x86_64. Cached under build/impossible/ by the
    commit and the patches."""
    if CONFIG.get("TH_IMPOSSIBLE_DYLIB"):
        path = Path(CONFIG.get("TH_IMPOSSIBLE_DYLIB")).expanduser()
        if not path.exists():
            raise HarnessError(f"TH_IMPOSSIBLE_DYLIB={path} does not exist")
        return path
    if platform.system() != "Darwin":
        raise HarnessError("ImpossiBLE's library is built with Xcode's clang for the iOS Simulator; this is not a Mac "
                           "(set TH_IMPOSSIBLE_DYLIB, or `th pod start --no-library` for a pod alone)")
    g7 = _checkout("g7sim-src", CONFIG.get("TH_G7SIM_REPO") or "LoopKit/g7sim", CONFIG.get("TH_G7SIM_REF") or "main")
    return build_impossible(g7, "g7sim", CONFIG.build_dir / "impossible")


def build_impossible(tree: Path, name: str, out_dir: Path, socket_patch: Path | None = None) -> Path:
    """The library as the emulator in `tree` (g7sim, or libre3sim: harness/cgmsim.py) builds it: the ImpossiBLE commit
    its simulator/build-impossible.sh pins, with its simulator/impossible-patches. `out_dir` holds that one library.
    `socket_patch` (harness/g7.py) lets a launch name the socket; it goes on top of patches that do not do so already."""
    script = tree / "simulator" / "build-impossible.sh"
    repo, commit = impossible_pin(script.read_text() if script.is_file() else "")
    patches = sorted((tree / "simulator" / "impossible-patches").glob("*.patch"))
    if socket_patch and not any(b"IMPOSSIBLE_SOCKET" in p.read_bytes() for p in patches):
        patches.append(socket_patch)
    digest = hashlib.sha256((repo + commit).encode() + b"".join(p.read_bytes() for p in patches)).hexdigest()[:12]
    out = out_dir / f"libImpossiBLE-{digest}.dylib"
    if out.exists():
        return out
    src = CONFIG.build_dir / "impossible-src"
    if not (src / ".git").exists():
        src.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(src, ignore_errors=True)
        _git(["clone", "--quiet", repo, str(src)], src.parent, timeout=900)
    else:
        _git(["fetch", "--quiet", "origin"], src, timeout=900)
    _git(["checkout", "--quiet", "--force", commit], src)
    _git(["clean", "-fdq"], src)
    for p in patches:
        _git(["apply", str(p)], src)
    lib = src / "Sources" / "ImpossiBLE"
    from . import xcode
    log(f"building ImpossiBLE {commit} with {len(patches)} of {name}'s patches -> {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["xcrun", "--sdk", "iphonesimulator", "clang", "-dynamiclib", "-fobjc-arc", "-fmodules",
           "-mios-simulator-version-min=15.0", "-arch", "arm64", "-arch", "x86_64",
           "-I", str(lib / "include"), "-I", str(lib), "-framework", "Foundation", "-framework", "CoreBluetooth",
           "-install_name", "@rpath/libImpossiBLE.dylib", *map(str, sorted(lib.glob("*.m"))), "-o", str(out)]
    try:
        run(cmd, timeout=600, env=xcode.developer_env(), quiet=True)
        run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(out)], timeout=60, quiet=True)
    except HarnessError:
        out.unlink(missing_ok=True)
        raise
    for stale in out.parent.glob("libImpossiBLE-*.dylib"):
        if stale != out:
            stale.unlink(missing_ok=True)
    return out


# ---------------- the app's source: what a pod needs of it -----------------

def supports_impossible(src: Path) -> bool | None:
    """Whether the checkout's OmnipodKit talks to a pod through ImpossiBLE in the Simulator (it looks for ImpossiBLE's
    CBSPeripheral class; older ones always mock the pod there). None: the checkout has no OmnipodKit."""
    path = Path(src) / SUPPORT_SOURCE
    if not path.is_file():
        return None
    return SUPPORT_TOKEN in path.read_text(errors="replace")


def check_source(src: Path, app_name: str = "the app") -> None:
    """Fails before a build whose app could only mock the pod."""
    if CONFIG.bool("TH_POD_ASSUME_SUPPORTED"):
        return
    found = supports_impossible(src)
    if found:
        return
    what = (f"{src} has no OmnipodKit submodule" if found is None
            else f"the OmnipodKit in {src} always mocks the pod in the Simulator: it has no ImpossiBLE support "
                 f"(no {SUPPORT_TOKEN} in {SUPPORT_SOURCE})")
    raise HarnessError(f"--pump pod-*: {what}, so {app_name} would never talk to the simulated pod. Trio dev and "
                       "LoopWorkspace next-dev pin an OmnipodKit that does (loopandlearn/OmnipodKit next-dev): use such "
                       "a branch (--branch next-dev for Loop) or --submodule OmnipodKit@next-dev. "
                       "TH_POD_ASSUME_SUPPORTED=1 skips this check")


def o5_data_path(src: Path) -> Path:
    return Path(src) / "OmnipodKit" / "OmnipodKit" / "O5Data.swift"


def o5_data(ref: str | None = None) -> str:
    """O5Data.swift: the Omnipod 5 registration data OmnipodKit needs before it pairs (pod's `cmd/o5keypair -swift`).
    TH_POD_O5DATA names one made earlier; otherwise it is generated once and kept in build/pod-o5/, so a rebuild
    compiles the same file. It defines O5RegistrationDataInstall, which OmnipodKit looks up at start."""
    if CONFIG.get("TH_POD_O5DATA"):
        path = Path(CONFIG.get("TH_POD_O5DATA")).expanduser()
        if not path.is_file():
            raise HarnessError(f"TH_POD_O5DATA={path} does not exist")
        return path.read_text()
    cached = CONFIG.build_dir / "pod-o5" / "O5Data.swift"
    if cached.is_file() and "O5RegistrationDataInstall" in cached.read_text():
        return cached.read_text()
    if not which("go"):
        raise HarnessError("Omnipod 5 registration data is generated with Go (pod's cmd/o5keypair) and Go is not "
                           "installed (brew install go), or set TH_POD_O5DATA to an O5Data.swift")
    src, _ = source(ref)
    log("generating Omnipod 5 registration data (pod cmd/o5keypair -swift)")
    text = run(["go", "run", "./cmd/o5keypair", "-swift"], cwd=src, timeout=600, quiet=True).stdout
    if "O5RegistrationDataInstall" not in text:
        raise HarnessError(f"pod's o5keypair wrote no O5RegistrationDataInstall:\n{text[:400]}")
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(text)
    return text


def remove_stale_o5_data(src: Path) -> bool:
    """Removes an O5Data.swift the harness wrote and an interrupted build left in the checkout. A file without the
    harness's marker is the checkout owner's and stays."""
    path = o5_data_path(src)
    try:
        if path.is_file() and path.read_text(errors="replace").startswith(O5_MARKER):
            path.unlink()
            log(f"removed the harness's {path} left by an earlier build")
            return True
    except OSError as e:
        log(f"could not remove {path}: {e}")
    return False


@contextlib.contextmanager
def o5_registration(src: Path, ref: str | None = None):
    """For the length of a build: O5Data.swift in the checkout's OmnipodKit (a synchronized folder in its Xcode
    project, so the file is compiled without a project change), removed afterwards whatever the build did. The
    checkout's own O5Data.swift, if it has one, is used as it is and left alone."""
    dest = o5_data_path(src)
    if not dest.parent.is_dir():
        raise HarnessError(f"{dest.parent} does not exist: this checkout has no OmnipodKit to build Omnipod 5 "
                           "registration data into")
    remove_stale_o5_data(src)
    if dest.exists():
        log(f"{dest} is the checkout's own; building with it")
        yield dest
        return
    text = o5_data(ref)
    dest.write_text(O5_MARKER + "\n" + text)
    try:
        yield dest
    finally:
        dest.unlink(missing_ok=True)


# ---------------- the supervisor -----------------

QUICK_EXIT = 3.0           # a pod gone this soon after it started did not come up
MAX_QUICK_EXITS = 5


def _say(text: str) -> None:
    print(f"{MARK} {time.strftime('%H:%M:%S')} {text}", flush=True)


def paired(pod_state: Path) -> bool:
    """Whether the pod in a state file has been paired: it holds a long-term key. An unpaired pod must not be
    restored: its empty key comes back from the file as a key, and the pod then waits for a session instead of a
    pairing (seen with pod b941618)."""
    try:
        m = re.search(r"^ltk\s*=\s*\[([^\]]*)\]", pod_state.read_text(errors="replace"), re.M)
    except OSError:
        return False
    return bool(m and m.group(1).strip())


def supervise(cmd: list[str], pod_state: Path, fresh: bool) -> int:
    """Keeps one pod running until told to stop (SIGTERM). The pod exits 0 once the app has deactivated it, and with
    an error when it crashes (which `crashNextCommand` does on purpose): the first is followed by a new pod
    (`-fresh`), the second by the same pod from its state file, unless it had not been paired yet (`paired`), which
    a new pod replaces too. Gives up when the pod will not stay up."""
    stopping = False
    child: subprocess.Popen | None = None

    def on_signal(signum, frame):
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    quick, n = 0, 0
    while not stopping:
        new = fresh or not paired(pod_state)
        n += 1
        _say(f"start {n}: " + ("the same pod, from its state" if not new else
                               "a new pod" if fresh else "a new pod (the last one had not been paired)"))
        started = time.time()
        child = subprocess.Popen(cmd + (["-fresh"] if new else []))
        rc = child.wait()
        if stopping:
            break
        if rc == 0:
            _say("the pod was deactivated; a new pod takes its place")
            fresh = True
        else:
            _say(f"the pod exited with status {rc}; starting it again")
            fresh = False
        quick = quick + 1 if time.time() - started < QUICK_EXIT else 0
        if quick >= MAX_QUICK_EXITS:
            _say(f"the pod exited within {QUICK_EXIT:g} s {quick} times in a row; giving up")
            return 1
        time.sleep(1)
    _say("stopped")
    return 0


# ---------------- the process -----------------

_STARTED: dict[int, subprocess.Popen] = {}      # supervisors this process started, to reap them when it stops them


def record() -> dict | None:
    """The pod this checkout was given (runs/.tmp/pod.json), running or not."""
    try:
        return read_json(STATE_FILE) or None
    except ValueError:
        return None


def current() -> dict | None:
    """The running pod's record, None when none runs."""
    from .faketandem import _alive
    state = record()
    return state if state and _alive(state.get("pid")) else None


def launch_env() -> dict[str, str]:
    """What the app needs in its environment to reach the pod: ImpossiBLE's library, injected. Empty when this
    checkout has no pod, or the pod was started without the library."""
    state = record()
    lib = (state or {}).get("dylib")
    return {"DYLD_INSERT_LIBRARIES": lib} if lib and Path(lib).exists() else {}


def socket_path() -> str:
    return CONFIG.get("TH_POD_SOCKET") or DEFAULT_SOCKET


def _socket_served(path: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            s.connect(path)
        return True
    except OSError:
        return False


def prepare(ref: str | None = None, *, library: bool = True) -> dict:
    """The pod's binary and ImpossiBLE's library, built if need be. A run does this before its app build, so a pod
    that cannot be built ends the run in a minute and not after the build. The result is `start`'s `reuse`."""
    path, info = binary(ref)
    out = {"binary": str(path), **info}
    if library:
        out["dylib"] = str(impossible_dylib())
    return out


def start(*, mode: str = "dash", fresh: bool = True, ref: str | None = None, library: bool = True,
          startup_timeout: float = 60.0, reuse: dict | None = None) -> dict:
    """A pod of `mode` for the app to pair (any running one is stopped). `fresh=False` brings back the pod in the
    state file, as it was when it stopped. `reuse`, an earlier pod's record, runs its binary and library without
    fetching or building them again, on the same API port. `library=False` starts the pod alone, for an app that gets
    ImpossiBLE some other way (launched from Xcode with DYLD_INSERT_LIBRARIES in its scheme)."""
    from .faketandem import _free_port
    if mode not in MODES:
        raise HarnessError(f"unknown pod type {mode!r} ({' | '.join(MODES)})")
    if not fresh and not paired(POD_STATE_FILE):
        raise HarnessError(f"no paired pod to bring back (none in {POD_STATE_FILE}); start a new one")
    reuse = reuse or {}
    if reuse.get("binary") and Path(reuse["binary"]).exists():
        path, info = Path(reuse["binary"]), {k: reuse[k] for k in ("source", "ref", "sha") if reuse.get(k)}
    else:
        path, info = binary(ref)
    dylib = None
    if library:
        dylib = Path(reuse["dylib"]) if reuse.get("dylib") and Path(reuse["dylib"]).exists() else impossible_dylib()
    from . import cgmsim
    cgmsim.refuse_other_provider("pod")
    stop()     # only now: a start that cannot go ahead leaves the running pod alone
    sock = socket_path()
    if _socket_served(sock):
        raise HarnessError(f"{sock} is served by another ImpossiBLE provider (ImpossiBLE's menu bar app, g7sim, another "
                           "checkout's pod): quit it first; the library connects an app to that one socket")
    api_port = int(str(reuse.get("api", "")).rsplit(":", 1)[-1]) if reuse.get("api") else _free_port()
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    if fresh:
        POD_STATE_FILE.unlink(missing_ok=True)
    cmd = [str(path), "-transport", "impossible", "-socket", sock, "-api", f"{HOST}:{api_port}",
           "-state", str(POD_STATE_FILE), "-mode", mode, "-q"]
    log(f"starting pod ({MODES[mode]}, {'a new pod' if fresh else 'the earlier pod'}): socket {sock}, "
        f"API http://{HOST}:{api_port}, log {LOG_FILE}")
    with open(LOG_FILE, "w") as fh:
        # its own session, so it outlives this command and a stop takes the supervisor and the pod together
        proc = subprocess.Popen([sys.executable, "-m", "harness.pod", str(POD_STATE_FILE), "1" if fresh else "0", *cmd],
                                stdout=fh, stderr=subprocess.STDOUT, cwd=str(REPO_ROOT), start_new_session=True)
    _STARTED[proc.pid] = proc
    state = {"pid": proc.pid, "api": f"http://{HOST}:{api_port}", "socket": sock, "log": str(LOG_FILE),
             "pod_state": str(POD_STATE_FILE), "mode": mode, "binary": str(path), "dylib": str(dylib) if dylib else "",
             **info, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    deadline = time.time() + startup_timeout
    while True:
        if proc.poll() is not None:
            raise HarnessError(f"pod did not stay up ({proc.returncode}):\n{_tail()}")
        try:
            status = _http(state["api"], "GET", "/status", timeout=2)
            break
        except HarnessError:
            if time.time() > deadline:
                _kill(proc.pid)
                raise HarnessError(f"pod's API did not come up in {startup_timeout:.0f}s:\n{_tail()}")
            time.sleep(0.5)
    # a pod brought back keeps the type it was paired as, whatever was asked for
    state["mode"] = status.get("mode") or mode
    write_json(STATE_FILE, state)
    return state


def _kill(pid: int) -> None:
    from .faketandem import _alive
    try:
        os.killpg(pid, signal.SIGTERM)
        for _ in range(20):
            if not _alive(pid):
                break
            time.sleep(0.25)
        else:
            os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc = _STARTED.pop(pid, None)
    if proc:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _tail(n: int = 30) -> str:
    try:
        return "\n".join(LOG_FILE.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def stop(save_to: Path | None = None) -> bool:
    """Stop the pod and forget it for launches; with `save_to` (a run directory), first keep its status and log
    there. The pod's own state file stays, for `start(fresh=False)`. Returns whether one was running."""
    state = current()
    if save_to and (state or LOG_FILE.exists()):
        save(save_to)
    if state:
        _kill(state["pid"])
        log(f"stopped pod (pid {state['pid']})")
    STATE_FILE.unlink(missing_ok=True)
    return bool(state)


def save(run_dir: Path) -> list[Path]:
    """The pod's side of a run, into its directory: pod/status.json and pod/pod.log."""
    out = Path(run_dir) / "pod"
    out.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        (out / "status.json").write_text(json.dumps(api("GET", "/status"), indent=2))
        written.append(out / "status.json")
    except HarnessError as e:
        log(f"pod status not saved: {e}")
    if LOG_FILE.exists():
        shutil.copy2(LOG_FILE, out / "pod.log")
        written.append(out / "pod.log")
    return written


def log_lines() -> list[str]:
    try:
        return LOG_FILE.read_text(errors="replace").splitlines()
    except OSError:
        return []


def restarts(lines: list[str] | None = None) -> tuple[int, int]:
    """(pods so far, restarts of a pod after an error) since the start, from the supervisor's lines in the log."""
    lines = log_lines() if lines is None else lines
    mine = [l for l in lines if l.startswith(MARK)]
    return (sum("a new pod" in l and "start " in l for l in mine), sum("the same pod" in l for l in mine))


# ---------------- the API -----------------

def _http(base: str, method: str, path: str, body=None, timeout: float = 30, name: str = "pod"):
    import requests
    try:
        r = requests.request(method, base + path, json=body, timeout=timeout)
    except requests.RequestException as e:
        raise HarnessError(f"{name} {method} {path}: {e}") from e
    if r.status_code >= 400:
        raise HarnessError(f"{name} {method} {path} -> {r.status_code}: {r.text.strip()[:500]}")
    if not r.content:
        return None
    try:
        return r.json()
    except ValueError:
        return r.text


def _not_running() -> HarnessError:
    if record():
        return HarnessError("the pod is not running (its supervisor is gone; see `th pod log`): `th pod new` starts a "
                            "new one")
    return HarnessError("no pod is running (`th pod start`, or trio-test-e2e --pump pod-dash|pod-o5)")


def pod_api(target: str, method: str, path: str, body=None):
    """One request to the running pod (REMOTE: the daemon makes it for a sandboxed caller)."""
    state = current()
    if not state:
        raise _not_running()
    return _http(state["api"], method.upper(), path if path.startswith("/") else "/" + path, body)


def pod_new(target: str, mode: str | None = None) -> dict:
    """A new, unpaired pod in place of this checkout's (REMOTE: started by the daemon, outside a caller's sandbox),
    from the same binary and library. The app keeps believing in the pod it had until it is told otherwise."""
    state = record()
    if not state:
        raise _not_running()
    return start(mode=mode or state.get("mode") or "dash", fresh=True, reuse=state, library=bool(state.get("dylib")))


def remote(functions: dict, command: str, method: str, *args):
    """`functions[method]` (a module's REMOTE one) here, or in the sim daemon when one runs: the agent's sandbox can
    reach only its socket. `command` is the `th` command it serves, for the message about an older daemon."""
    from . import daemon as Dm
    if Dm.is_running("sim"):
        try:
            return Dm.RemoteDriver("sim", timeout=180)._call(method, *args)
        except HarnessError as e:
            if method in str(e) and "AttributeError" in str(e):
                raise HarnessError(f"the running sim daemon predates `{command}`; restart it: "
                                   "th --target sim daemon stop, then daemon start") from None
            raise
    return functions[method]("sim", *args)


def _remote(method: str, *args):
    return remote(globals(), "th pod", method, *args)


def api(method: str, path: str, body=None):
    return _remote("pod_api", method, path, body)


def new_pod(mode: str | None = None) -> dict:
    return _remote("pod_new", mode)


def status() -> dict:
    return api("GET", "/status")


def alert_names(mask: int) -> list[str]:
    return [ALERT_SLOTS[i] for i in range(8) if mask & (1 << i)]


def fault_text(code: int) -> str:
    return f"0x{code:02X}" + (f" ({FAULT_NAMES[code]})" if code in FAULT_NAMES else "")


def summary(s: dict | None = None) -> list[str]:
    """What the pod holds, as a person reading its control panel would put it."""
    s = s or status()
    kind = s.get("podType") or MODES.get(s.get("mode") or "", "pod")
    if s.get("paired"):
        pairing = f"paired{' with controller ' + s['controller'] if s.get('controller') else ''}"
    else:
        pairing = "not paired yet: waiting for the app's Pair Pod"
    lines = [f"{kind}{' ' + s['id'] if s.get('id') else ''}: {pairing}; "
             f"{'connected' if s.get('connected') else 'not connected'}; {s.get('progressName') or s.get('progress')}"]
    minutes = int(s.get("minutesActive") or 0)
    lines.append(f"reservoir {float(s.get('reservoir') or 0):.2f} U, delivered {float(s.get('delivered') or 0):.2f} U; "
                 f"active {minutes // 60} h {minutes % 60} min (expires at 72 h, stops at 80 h)")
    if s.get("fault"):
        lines.append(f"FAULT {fault_text(int(s['fault']))} at minute {s.get('faultMinutes')}: delivery has stopped and "
                     "the pod has to be replaced")
    delivery = ["basal running" if s.get("basalActive") else "no basal (not started, or suspended)"]
    if s.get("tempBasalActive"):
        delivery.append(f"temp basal until {str(s.get('tempBasalEnd'))[:19]}")
    if s.get("bolusActive"):
        delivery.append(f"bolus in progress, {float(s.get('bolusRemaining') or 0):.2f} U to go")
    if s.get("extendedBolusActive"):
        delivery.append("extended bolus")
    lines.append("delivery: " + ", ".join(delivery))
    mask = int(s.get("alerts") or 0)
    lines.append("alerts: " + (", ".join(alert_names(mask)) + f" (mask 0x{mask:02X})" if mask else "none"))
    if s.get("crashNext"):
        lines.append(f"armed: crash {s['crashNext']} processing the next command")
    if s.get("signedRejected"):
        lines.append(f"signed commands rejected: {s['signedRejected']} (an Omnipod 5 refuses an insulin command that is "
                     "unsigned or signed by another controller; anything above zero is worth a note)")
    return lines


def wait_until_running(timeout: float = 240, interval: float = 3.0) -> dict | None:
    """The pod's status once it is paired, primed and delivering (progress 8 or 9); None when `timeout` passes first."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = status()
        if s.get("paired") and int(s.get("progress") or 0) in PROGRESS_DONE:
            return s
        time.sleep(interval)
    return None


# ---------------- the agent's notes -----------------

def agent_notes(run_dir: Path) -> str:
    """The CI / web UI agent's instructions for a run's pod (ci/agent-pod*.md); empty without one."""
    try:
        pump = json.loads((Path(run_dir) / "run.json").read_text()).get("pump") or {}
    except (OSError, ValueError):
        return ""
    if pump.get("kind") != "pod":
        return ""
    ci = REPO_ROOT / "ci"
    mode = pump.get("mode") or "dash"
    state = "paired" if pump.get("paired") else "walk"
    text = (ci / "agent-pod.md").read_text() + "\n" + (ci / f"agent-pod-{state}.md").read_text()
    if mode == "o5":
        text += "\n" + (ci / "agent-pod-o5.md").read_text()
    return "\n" + text.replace("{pod_type}", MODES.get(mode, mode))


if __name__ == "__main__":     # the supervisor: python -m harness.pod <pod state file> <1|0: start fresh> <pod command...>
    sys.exit(supervise(sys.argv[3:], Path(sys.argv[1]), sys.argv[2] == "1"))
