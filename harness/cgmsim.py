"""What the emulated CGMs share: a FreeStyle Libre 3 (harness/libre3.py, `--cgm libre3`) and a Dexcom G7 (harness/g7.py,
`--cgm g7`).

Each is a Go program that serves one sensor's Bluetooth on a Unix socket and an HTTP API on a loopback port, and an
ImpossiBLE library, injected into the app at launch, that connects the app to that socket. The sensor's module has what
is its own (its flags, its API, what "paired" means) and these names, which the pipeline, the web UI and the workflow use:

    KIND, NAME, SIM        "g7", "Dexcom G7", "g7sim"
    CADENCE                how often it reads, for the report's description of the run
    NOT_LOOP               why it is for Trio only
    prepare, check_source, start, stop, record, launch_env, summary

An app reaches one ImpossiBLE provider, so a checkout has one emulated CGM or one pod at a time (`refuse_other_provider`).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import pod as P
from .config import CONFIG, REPO_ROOT, daemon_socket
from .util import HarnessError, log, run, which

KINDS = ("libre3", "g7")
SOCKET_ENV = "IMPOSSIBLE_SOCKET"


def module(kind: str | None):
    """harness.libre3 or harness.g7; None for the app's own simulated CGM."""
    from . import g7, libre3
    return {"libre3": libre3, "g7": g7}.get(kind or "")


def refuse_other_provider(mine: str) -> None:
    """Fails when this checkout already has a pod or another emulated CGM set up. `mine`: the kind about to start."""
    if mine != "pod" and P.record():
        raise HarnessError("a pod is set up in this checkout, and an app can reach one ImpossiBLE provider only: "
                           "`th pod stop` first")
    for kind in KINDS:
        if kind != mine and module(kind).record():
            raise HarnessError(f"{module(kind).SIM} is set up in this checkout, and an app can reach one ImpossiBLE "
                               f"provider only: `th {kind} stop` first")


# ---------------- sources, the binary and the library -----------------

def source(name: str, prefix: str, checkout: str) -> tuple[Path, dict]:
    """A checkout of the emulator: <prefix>_DIR, else <prefix>_REPO at <prefix>_REF in build/<checkout>."""
    if CONFIG.get(f"{prefix}_DIR"):
        src = Path(CONFIG.get(f"{prefix}_DIR")).expanduser().resolve()
        if not (src / "go.mod").exists():
            raise HarnessError(f"{prefix}_DIR={src} is not a {name} checkout")
        return src, {"source": str(src), "sha": P._sha(src)}
    repo, ref = CONFIG.get(f"{prefix}_REPO"), CONFIG.get(f"{prefix}_REF")
    src = P._checkout(checkout, repo, ref)
    return src, {"source": repo if "://" in repo else f"https://github.com/{repo}.git", "ref": ref, "sha": P._sha(src)}


def prepare(name: str, prefix: str, get_source, *, library: bool = True, socket_patch: Path | None = None) -> dict:
    """The emulator's binary and its ImpossiBLE library, built if need be: {"binary", "dylib", "source", "ref", "sha"}."""
    own = CONFIG.get(f"{prefix}_BIN")
    dylib = library and CONFIG.get("TH_IMPOSSIBLE_DYLIB")
    src, info = get_source() if not own or (library and not dylib) else (None, {})
    if own:
        path, info = Path(own).expanduser(), {"source": own}
        if not path.exists():
            raise HarnessError(f"{prefix}_BIN={path} does not exist")
    else:
        if not which("go"):
            raise HarnessError(f"{name} is built from source and Go is not installed (brew install go), or set "
                               f"{prefix}_BIN")
        path = CONFIG.build_dir / f"{name}-bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        log(f"building {name} {info.get('sha') or ''} from {src}")
        run(["go", "build", "-o", str(path), "."], cwd=src, timeout=900, quiet=True)
    out = {"binary": str(path), **info}
    if dylib:
        out["dylib"] = str(P.impossible_dylib())       # TH_IMPOSSIBLE_DYLIB, checked
    elif library:
        out["dylib"] = str(P.build_impossible(src, name, CONFIG.build_dir / f"impossible-{name}",
                                              socket_patch=socket_patch))
    return out


def ready(reuse: dict | None, library: bool) -> bool:
    """Whether what `prepare` made (or an earlier record names) is still there to run."""
    reuse = reuse or {}
    return Path(reuse.get("binary") or "/nonexistent").exists() and \
        (not library or Path(reuse.get("dylib") or "/nonexistent").exists())


# ---------------- the process -----------------

def current(state: dict | None) -> dict | None:
    """The record of a sensor, None when its process is gone."""
    from .faketandem import _alive
    return state if state and _alive(state.get("pid")) else None


def socket_path(kind: str, prefix: str, dylib: str | None) -> str:
    """The socket the sensor is served on: this checkout's own, beside the harness daemons'. A library that does not
    read IMPOSSIBLE_SOCKET (TH_IMPOSSIBLE_DYLIB) knows only ImpossiBLE's one path."""
    if CONFIG.get(f"{prefix}_SOCKET"):
        return CONFIG.get(f"{prefix}_SOCKET")
    if dylib and SOCKET_ENV.encode() not in Path(dylib).read_bytes():
        return P.DEFAULT_SOCKET
    from .daemon import _socket_dir
    _socket_dir()
    return str(daemon_socket(kind))


def free_address(sock: str, prefix: str) -> str:
    """A loopback address for the API, once nothing else serves the sensor's socket."""
    from .faketandem import _free_port
    if P._socket_served(sock):
        raise HarnessError(f"{sock} is served by another ImpossiBLE provider: quit it first, or set {prefix}_SOCKET")
    return f"{P.HOST}:{_free_port()}"


def launch(name: str, cmd: list[str], *, api: str, sock: str, log_file: Path, tail, what: str, dylib: str | None,
           reuse: dict, startup_timeout: float) -> dict:
    """Starts the emulator in the background, waits for its API, and returns its record."""
    log(f"starting {name} ({what}): socket {sock}, API http://{api}, log {log_file}")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "w") as fh:
        # its own session, so it outlives this command. `POST /new` re-executes it under the same pid.
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, cwd=str(log_file.parent), start_new_session=True)
    P._STARTED[proc.pid] = proc
    state = {"pid": proc.pid, "api": f"http://{api}", "socket": sock, "log": str(log_file), "dylib": dylib or "",
             **{k: reuse[k] for k in ("binary", "source", "ref", "sha") if reuse.get(k)},
             "started": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    deadline = time.time() + startup_timeout
    while True:
        if proc.poll() is not None:
            raise HarnessError(f"{name} did not stay up ({proc.returncode}):\n{tail()}")
        try:
            P._http(state["api"], "GET", "/status", timeout=2, name=name)
            return state
        except HarnessError:
            if time.time() > deadline:
                P._kill(proc.pid)
                raise HarnessError(f"{name}'s API did not come up in {startup_timeout:.0f}s:\n{tail()}")
            time.sleep(0.2)


def quit_process(name: str, state: dict) -> None:
    P._kill(state["pid"])
    log(f"stopped {name} (pid {state['pid']})")
    if not P._socket_served(state["socket"]):
        Path(state["socket"]).unlink(missing_ok=True)


def save(run_dir: Path, kind: str, name: str, status, lines: list[str]) -> list[Path]:
    """The sensor's side of a run, into its directory: <kind>/status.json and <kind>/<name>.log. `status()` is asked
    now; a sensor that does not answer leaves only its log."""
    out = Path(run_dir) / kind
    out.mkdir(parents=True, exist_ok=True)
    written = []
    try:
        (out / "status.json").write_text(json.dumps(status(), indent=2))
        written.append(out / "status.json")
    except HarnessError as e:
        log(f"{name} status not saved: {e}")
    if lines:
        (out / f"{name}.log").write_text("\n".join(lines) + "\n")
        written.append(out / f"{name}.log")
    return written


def read_log(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def not_running(kind: str, name: str, record: dict | None) -> HarnessError:
    if record:
        return HarnessError(f"{name} is not running any more (see `th {kind} log`): `th {kind} new` starts a new sensor")
    return HarnessError(f"no {name} is running (`th {kind} start`, or trio-test-e2e --cgm {kind})")


# ---------------- the app's source -----------------

def supported(path: Path, token: str) -> bool:
    """Whether the driver's source file names what makes it reach the emulator."""
    return path.is_file() and token in path.read_text(errors="replace")


# ---------------- a run's CGM: the agent's notes -----------------

def run_cgm(run_dir: Path) -> dict:
    """run.json's `cgm`: {"kind": "libre3"|"g7", "paired": bool, ...}, {} for the app's simulated CGM."""
    try:
        return json.loads((Path(run_dir) / "run.json").read_text()).get("cgm") or {}
    except (OSError, ValueError):
        return {}


def agent_notes(run_dir: Path) -> str:
    """The CI / web UI agent's instructions for a run's emulated sensor (ci/agent-<kind>.md); empty without one."""
    cgm = run_cgm(run_dir)
    if not module(cgm.get("kind")):
        return ""
    state = ("trio-test-e2e has paired the sensor through the app's own screens; those screenshots are in the run."
             if cgm.get("paired") else
             "The sensor has **not** been paired yet: pair it first, as under \"Pairing a sensor\".")
    return "\n" + (REPO_ROOT / "ci" / f"agent-{cgm['kind']}.md").read_text().replace("{state}", state)


def smoke_note(run_dir: Path) -> str:
    """How the agent's prompt names the run's emulated CGM."""
    cgm = run_cgm(run_dir)
    m = module(cgm.get("kind"))
    if not m:
        raise HarnessError(f"{run_dir} has no emulated CGM")
    return (f"{m.NAME} on {m.SIM} (" + ("paired and connected" if cgm.get("paired")
                                        else "not paired yet: you pair it in the app") + "; see below)")
