"""`trio-test-harness webui`: run the e2e job from a browser, on this machine, and post the PR comment on demand.

    ./trio-test-harness webui                  # prints http://127.0.0.1:8787/?token=...
    ./trio-test-harness webui --port 9000 --open
    ./trio-test-harness webui --host 0.0.0.0        # other machines too (or TH_WEBUI_HOST in harness.env)

The form has the options of Combined e2e (.github/workflows/e2e.yml, whose job the workflow of each app and pump
calls; ./trio-test-ci picks among them), plus the target: rooted-vnc (the
jailbroken iPhone, default) or simulator. A job runs the workflow's stages here, with this Mac's harness.env, gh
login and claude login:

  inputs (ci/inputs.py) -> trio-test-e2e -> agent (claude -p, sandboxed as in CI) -> highlights review -> report.html

Nothing goes to GitHub until "Post PR comment" is pressed (or "post when done" was ticked). Jobs run one at a time
(one phone, one simulator) and first wait for any other trio-test-e2e on this machine. Each job's state is in
runs/.webui/<job>/ (job.json, log.txt, claude-settings.json); the run itself is a normal runs/<run> directory.

A finished job can be continued (harness/handoff.py): the agent's own conversation resumed on this Mac with full access
through Remote Control (optionally in a git worktree copy of the Trio checkout), or a Claude Code cloud session.

Access needs the token in the printed URL (kept in runs/.tmp/webui-token, stored as a SameSite=Strict cookie):
the server can build, drive the phone and comment as you, so other pages and other users must not reach it.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import queue
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import CONFIG, REPO_ROOT
from .faketandem import SCENARIOS as FT_SCENARIOS
from .models import DEFAULT_MODEL, EFFORTS
from .util import HarnessError, lan_ip, log, read_json, write_json

JOBS_DIR = CONFIG.runs_dir / ".webui"
TOKEN_FILE = REPO_ROOT / "runs" / ".tmp" / "webui-token"
COOKIE = "th_webui"
TARGETS = {"rooted-vnc": "rooted-vnc", "simulator": "sim"}      # form value -> harness target
ACTIVE = {"queued", "waiting", "running"}
PAGE = Path(__file__).with_name("webui.html")
SCREENS_DIR = JOBS_DIR / "screens"
SHOT_NAME = re.compile(r"^[\w.-]+\.png$")
# After its agent_minutes an agent pass is told, after every tool call, to wrap up (ci/agent-deadline.py), and this many
# minutes later it is stopped; .github/workflows/e2e.yml has the same (AGENT_GRACE_MINUTES).
AGENT_GRACE_MINUTES = 5
MODEL = re.compile(r"^[\w.:\[\]-]{1,80}$")


def _ci(name: str):
    """A module from ci/ (not a package; claude-sandbox has a dash in its name)."""
    spec = importlib.util.spec_from_file_location("ci_" + name.replace("-", "_"), REPO_ROOT / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


# ---------------- jobs -----------------

class Job:
    def __init__(self, path: Path, data: dict):
        self.dir, self.data = path, data
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self._continuations = None
        self._steps: list[str] = []      # trio-test-e2e steps seen in log.txt ("== stage: build"), in order
        self._steps_off = 0

    @property
    def continuations(self):
        from .handoff import Continuations
        if self._continuations is None:
            self._continuations = Continuations(self.dir)
        return self._continuations

    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def log_path(self) -> Path:
        return self.dir / "log.txt"

    def save(self) -> None:
        with self.lock:
            tmp = self.dir / "job.json.tmp"
            write_json(tmp, self.data)
            tmp.replace(self.dir / "job.json")

    def update(self, **kw) -> None:
        with self.lock:
            self.data.update(kw)
            self.save()

    def note(self, msg: str) -> None:
        with open(self.log_path, "a") as fh:
            fh.write(f"\n[webui {dt.datetime.now():%H:%M:%S}] {msg}\n")

    def stage(self, name: str, status: str, note: str = "") -> None:
        with self.lock:
            st = self.data.setdefault("stages", {}).setdefault(name, {})
            st["status"] = status
            st["started" if status == "running" else "ended"] = _now()
            if note:
                st["note"] = note
            self.save()

    def sh(self, cmd: list[str], env: dict, timeout: float | None = None) -> tuple[int, str]:
        """Run cmd with its output appended to log.txt; returns (exit code or -1 on timeout/cancel, its output)."""
        if self.cancelled:
            return -1, ""
        self.note("$ " + " ".join(cmd if cmd[0] != "bash" else cmd[:2] + ["…"]))
        start = self.log_path.stat().st_size
        with open(self.log_path, "a") as fh:
            p = subprocess.Popen(cmd, cwd=REPO_ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            self.proc = p
            try:
                rc = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.note(f"time limit ({timeout / 60:.0f} min) reached; stopping")
                _kill(p)
                rc = -1
            finally:
                self.proc = None
        with open(self.log_path, "rb") as fh:
            fh.seek(start)
            out = fh.read().decode(errors="replace")
        return (-1 if self.cancelled else rc), out

    def e2e_steps(self) -> list[str]:
        """The trio-test-e2e steps reached so far (checkout, build, install, launch, smoke, report), read from the new
        part of log.txt only: a build log is several MB."""
        with self.lock:
            if self.data.get("e2e_steps") and (self.data.get("stages", {}).get("e2e") or {}).get("status") != "running":
                return self.data["e2e_steps"]
            try:
                with open(self.log_path, "rb") as fh:
                    fh.seek(self._steps_off)
                    chunk = fh.read()
            except OSError:
                return self._steps
            end = chunk.rfind(b"\n") + 1           # a partial last line is read again next time
            self._steps_off += end
            for m in re.finditer(rb"== stage: ([a-z]+)", chunk[:end]):
                name = m.group(1).decode()
                if name not in self._steps:
                    self._steps.append(name)
            return self._steps

    def cancel(self) -> None:
        self.cancelled = True
        if self.proc:
            _kill(self.proc)

    def run_dir(self) -> Path | None:
        rd = self.data.get("run_dir")
        return Path(rd) if rd and Path(rd).is_dir() else None

    def public(self, full: bool = False) -> dict:
        with self.lock:
            d = dict(self.data, id=self.id)
        rd = self.run_dir()
        d["has_report"] = bool(rd and (rd / "report.html").exists())
        d["e2e_steps"] = self.e2e_steps()
        if rd:
            meta = read_json(rd / "run.json", {}) or {}
            d["run_status"], d["run_summary"] = meta.get("status"), meta.get("summary")
            d["run_name"] = rd.name
        if full and rd:
            s = rd / "agent-summary.md"
            d["agent_summary"] = s.read_text() if s.exists() else ""
            hl = read_json(rd / "highlights.json", None)
            d["verdict"] = hl.get("verdict") if isinstance(hl, dict) else None
            from . import handoff as H
            d["continuations"] = self.continuations.list()
            d["agent_session"] = H.agent_session(rd, self.data.get("agent_session"))
            if d["agent_session"] and d["agent_session"] != self.data.get("agent_session"):
                self.update(agent_session=d["agent_session"])      # found by its prompt (older job): look once
            d["pr_session"] = H.pr_session(rd)
        return d


def _kill(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _base_env() -> dict:
    """This environment minus Claude Code's session variables (the webui may be started from inside Claude Code;
    the agent's `claude -p` must be a fresh top-level session, and trio-test-e2e must not think it is nested)."""
    env = {k: v for k, v in os.environ.items()
           if k != "CLAUDECODE" and not (k.startswith("CLAUDE_CODE_") and k != "CLAUDE_CODE_OAUTH_TOKEN")}
    env.pop("TH_RUN", None)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _job_env(inp: dict) -> dict:
    env = _base_env()
    env["TH_APP"] = inp.get("app") or "trio"     # every harness command of the job, the agent's included
    env["TH_BUILD_LOG_STDOUT"] = "1"      # the full xcodebuild output streams into the job log
    if inp.get("xcode"):
        env["TH_XCODE_APP"] = inp["xcode"]
    if inp["target"] == "simulator":
        if inp.get("sim_device"):
            env["TH_SIM_DEVICE"] = inp["sim_device"]
        if inp.get("sim_runtime"):
            env["TH_SIM_RUNTIME"] = inp["sim_runtime"]
        from .buildoptions import SENSOR_REFS
        env.update({name: inp[key] for key, name in SENSOR_REFS.items() if inp.get(key)})
    return env


def _server_alive(pid) -> bool:
    """Is `pid` another running `trio-test-harness webui`, or the `trio-test-harness job run` whose job it is
    (harness/jobrun.py records its own pid as the job's server)?"""
    if not isinstance(pid, int) or pid == os.getpid():
        return False
    cp = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return "webui" in cp.stdout or re.search(r"\bjob run\b", cp.stdout) is not None


def create_job(form: dict) -> Job:
    """A new queued job record under runs/.webui/<id>/ from a form (the web UI's, or `job run`'s -f inputs): validated
    by `Manager.validate`, mapped onto trio-test-e2e flags by ci/inputs.py. Raises ValueError for a bad form."""
    inp = Manager.validate(form)
    e2e_args, pr = _ci("inputs").plan(inp["trio"], inp["submodules"], inp["cherry_pick"], inp["submodule_cherry_pick"],
                                      inp["app"])
    jid = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    while (JOBS_DIR / jid).exists():
        jid += "x"
    (JOBS_DIR / jid).mkdir(parents=True)
    job = Job(JOBS_DIR / jid, {"created": _now(), "status": "queued", "inputs": inp, "e2e_args": e2e_args,
                               "pr": pr, "stages": {}, "comment": None, "server_pid": os.getpid()})
    job.save()
    job.log_path.touch()
    return job




class Manager:
    def __init__(self):
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self.queue: queue.Queue[str] = queue.Queue()
        for d in sorted(JOBS_DIR.iterdir()):
            data = read_json(d / "job.json", None) if d.is_dir() else None
            if not isinstance(data, dict):
                continue
            job = Job(d, data)
            if data.get("status") in ACTIVE and _server_alive(data.get("server_pid")):
                continue                               # another web UI (a second instance) owns it: leave it alone
            if data.get("status") in ACTIVE:           # the server stopped while it was queued or running
                for st in (data.get("stages") or {}).values():
                    if st.get("status") == "running":
                        st["status"] = "interrupted"
                job.update(status="interrupted")
            if (data.get("comment") or {}).get("status") == "posting":
                job.update(comment={**data["comment"], "status": "unknown",
                                    "error": "the server stopped while posting; check the PR"})
            self.jobs[job.id] = job
        threading.Thread(target=self._worker, daemon=True, name="webui-worker").start()

    # --- submission ---

    def submit(self, form: dict) -> Job:
        job = create_job(form)
        self.jobs[job.id] = job
        self.queue.put(job.id)
        return job

    @staticmethod
    def validate(f: dict) -> dict:
        def text(k, n=300):
            v = str(f.get(k) or "").strip()
            if len(v) > n:
                raise ValueError(f"{k}: too long")
            return v
        target = text("target") or "rooted-vnc"
        if target not in TARGETS:
            raise ValueError(f"target must be one of {', '.join(TARGETS)}")
        app = text("app") or "trio"
        if app not in ("trio", "loop"):
            raise ValueError("app must be trio or loop")
        conf = text("configuration") or "Debug"
        if conf not in ("Debug", "Release"):
            raise ValueError("configuration must be Debug or Release")
        model = text("claude_model") or DEFAULT_MODEL
        if not MODEL.match(model):
            raise ValueError("claude_model: letters, digits and . : - [ ] only")
        effort = text("claude_effort")
        if effort and effort not in EFFORTS:
            raise ValueError(f"claude_effort: {', '.join(EFFORTS)}, or blank for the default")
        try:
            minutes = int(f.get("agent_minutes") or 30)
        except (TypeError, ValueError):
            raise ValueError("agent_minutes must be a number") from None
        if not 1 <= minutes <= 180:
            raise ValueError("agent_minutes must be between 1 and 180")
        devices = text("devices") or "phone"
        if devices not in ("auto", "phone", "phone+watch"):
            raise ValueError("devices: auto, phone or phone+watch")
        if devices == "phone+watch" and target != "simulator":
            raise ValueError("devices: the watch runs only beside the simulator")
        xcode = text("xcode")
        if xcode and xcode not in _xcodes():
            raise ValueError(f"xcode: {xcode} is not installed")
        pump, pump_setup = text("pump") or "simulator", text("pump_setup") or "preseed"
        from .pipeline import PUMPS
        if pump not in PUMPS or pump_setup not in ("preseed", "walk"):
            raise ValueError(f"pump: {', '.join(PUMPS)}; pump_setup: preseed or walk")
        if pump == "faketandem" and (target != "simulator" or conf != "Debug"):
            raise ValueError("pump: faketandem runs on the simulator, in a Debug build")
        if pump.startswith("pod-") and target != "simulator":
            raise ValueError("pump: the pod emulator runs on the simulator")
        cgm = text("cgm") or "simulator"
        from .pipeline import CGMS
        if cgm not in CGMS:
            raise ValueError(f"cgm: {', '.join(CGMS)}")
        if cgm != "simulator" and (target != "simulator" or app != "trio" or pump.startswith("pod-")):
            raise ValueError(f"cgm: {cgm} runs with Trio on the simulator, and not with a pod")
        pump_scenario, faketandem_ref = text("pump_scenario", 200), text("faketandem_ref", 100)
        pod_ref = text("pod_ref", 100)
        if pod_ref and not re.fullmatch(r"[\w./-]+", pod_ref):
            raise ValueError("pod_ref: letters, digits and . / - _ only")
        from .buildoptions import SENSOR_REFS
        sensor_refs = {key: text(key, 100) for key in SENSOR_REFS}      # from `job run`; the page has no fields for them
        for key, ref in sensor_refs.items():
            if ref and not re.fullmatch(r"[\w./-]+", ref):
                raise ValueError(f"{key}: letters, digits and . / - _ only")
        # several presets, run one after another (harness/rounds.py), override the single choice
        pump_scenario = text("pump_scenarios", 1000) or pump_scenario
        if pump_scenario and pump != "faketandem":
            raise ValueError("pump_scenario: pump history is for the faketandem pump")
        if pump_scenario and pump_scenario != "auto":
            names = [n.strip() for n in pump_scenario.split(",") if n.strip()]
            if not names or any(n not in FT_SCENARIOS for n in names):
                raise ValueError(f"pump_scenario: auto, or presets ({', '.join(FT_SCENARIOS)}), comma-separated, "
                                 "or blank for none")
            from . import rounds
            try:
                rounds.parse(",".join(names))
            except HarnessError as e:
                raise ValueError(f"pump_scenario: {e}") from None
            pump_scenario = ",".join(names)
        if faketandem_ref and not re.fullmatch(r"[\w./-]+", faketandem_ref):
            raise ValueError("faketandem_ref: letters, digits and . / - _ only")
        nightscout = bool(f.get("nightscout"))
        if nightscout and (target != "simulator" or app != "trio"):
            raise ValueError("nightscout: for Trio on the simulator")
        return {"app": app, "target": target, "trio": text("trio"), "submodules": text("submodules", 1000),
                "cherry_pick": text("cherry_pick", 1000), "submodule_cherry_pick": text("submodule_cherry_pick", 1000),
                "configuration": conf, "skip_onboarding": bool(f.get("skip_onboarding", True)),
                "cgm_sim": bool(f.get("cgm_sim", f.get("smoke", True))),
                "pump_sim": bool(f.get("pump_sim", f.get("smoke", True))), "claude_model": model,
                "claude_effort": effort, "agent_instructions": text("agent_instructions", 4000), "agent_minutes": minutes,
                "post_comment": bool(f.get("post_comment")), "xcode": xcode, "agent": bool(f.get("agent", True)),
                "sim_device": text("sim_device", 100), "sim_runtime": text("sim_runtime", 100),
                "devices": devices, "watch_model": text("watch_model", 100),
                "pump": pump, "pump_setup": pump_setup, "pump_scenario": pump_scenario, "faketandem_ref": faketandem_ref,
                "pod_ref": pod_ref, **sensor_refs, "cgm": cgm, "nightscout": nightscout}

    # --- running ---

    def _worker(self) -> None:
        while True:
            job = self.jobs.get(self.queue.get())
            if not job or job.cancelled:
                continue
            try:
                self._wait_for_others(job)
                if not job.cancelled:
                    job.update(status="running", started=_now())
                    run_job(job)
            except Exception as e:  # noqa: BLE001
                job.note(f"webui error: {type(e).__name__}: {e}")
                job.update(status="failed", error=str(e))
            if job.cancelled:
                job.update(status="cancelled")
            job.update(finished=_now())

    @staticmethod
    def _wait_for_others(job: Job) -> None:
        """Wait while anything holds the job's target (the device lock, harness/busy.py; `th busy` shows it)."""
        from . import busy
        target, announced = TARGETS[job.data["inputs"]["target"]], False
        while not job.cancelled and (h := busy.holder(target)):
            if not announced:
                job.update(status="waiting")
                job.note(f"waiting for {target}: {busy.describe(h)}")
                announced = True
            time.sleep(5)


def _sims(inp: dict) -> list[str]:
    """The fake devices a job sets up (jobs from before the split have one "smoke" flag). The faketandem pump is
    seeded or walked and a pod is paired or left (`_pairs_pod`), so neither comes with the Pump Simulator."""
    old = inp.get("smoke", True)
    from . import cgmsim
    cgm = "CGM Simulator" if inp.get("app") == "loop" else "Glucose Simulator"
    if emulated := cgmsim.module(inp.get("cgm")):
        cgm = emulated.NAME
    emulated = (inp.get("pump") or "simulator") != "simulator"
    return [n for n, k in ((cgm, "cgm_sim"), ("Pump Simulator", "pump_sim"))
            if inp.get(k, old) and not (emulated and k == "pump_sim")]


def _pairs_pod(inp: dict) -> bool:
    """Whether trio-test-e2e's smoke stage pairs the job's pod itself (pipeline.pairs_pod)."""
    return (inp.get("pump") or "").startswith("pod-") and (inp.get("pump_setup") or "preseed") == "preseed"


def run_job(job: Job) -> None:
    """The workflow's steps: e2e -> agent -> highlights -> report.html -> (optional) PR comment."""
    inp = job.data["inputs"]
    target = TARGETS[inp["target"]]
    env = _job_env(inp)
    py = sys.executable
    extra = f"\nFocus from the person who started this run:\n{inp['agent_instructions']}\n" if inp["agent_instructions"] else ""

    # --- trio-test-e2e: checkout, build, install, launch, smoke, report ---
    job.stage("e2e", "running")
    cmd = ["./trio-test-e2e", "--mode", inp["target"], "--yes", "--no-agent", "--comment", "never",
           "--configuration", inp["configuration"], "--onboarding", "preseed" if inp["skip_onboarding"] else "walk",
           *job.data["e2e_args"]]
    # The fake CGM/pump setup steps are left out of report.html and the comment, as in CI.
    sims = _sims(inp)
    # a pod to pair, or a Nightscout to connect, keeps the smoke stage, whichever simulators were ticked
    more_setup = _pairs_pod(inp) or bool(inp.get("nightscout"))
    cmd += ["--hide-setup-screenshots"] if sims or more_setup else ["--no-smoke"]
    cmd += ["--no-cgm-sim"] if sims == ["Pump Simulator"] or (not sims and more_setup) else []
    cmd += ["--no-pump-sim"] if (sims or inp.get("nightscout")) and "Pump Simulator" not in sims else []
    if inp["target"] == "simulator":
        cmd += ["--devices", inp.get("devices") or "phone"]
        cmd += ["--watch-model", inp["watch_model"]] if inp.get("watch_model") else []
    if inp.get("pump") == "faketandem":
        cmd += ["--pump", "faketandem", "--pump-setup", inp.get("pump_setup") or "preseed"]
        cmd += ["--pump-scenario", inp["pump_scenario"]] if inp.get("pump_scenario") else []
        cmd += ["--faketandem-ref", inp["faketandem_ref"]] if inp.get("faketandem_ref") else []
    elif (inp.get("pump") or "").startswith("pod-"):
        cmd += ["--pump", inp["pump"], "--pump-setup", inp.get("pump_setup") or "preseed"]
        cmd += ["--pod-ref", inp["pod_ref"]] if inp.get("pod_ref") else []
    cmd += ["--cgm", inp["cgm"]] if inp.get("cgm", "simulator") != "simulator" else []
    cmd += ["--nightscout"] if inp.get("nightscout") else []
    rc, out = job.sh(cmd, env)
    # The pipeline prints its run directory at the end ("run: <dir>"); runs/.current may belong to another session.
    m = re.findall(r"^run:\s+(/\S.*)$", out, re.M)
    if m:
        job.update(run_dir=m[-1].strip())
    job.update(e2e_steps=list(job.e2e_steps()))
    job.stage("e2e", "passed" if rc == 0 else "failed")
    rd = job.run_dir()

    # --- agent: Claude Code tests what the PR describes, sandboxed as in CI ---
    agent_failed = False
    evidence_saved = False
    if rc == 0 and rd and not inp.get("agent", True):
        job.stage("agent", "skipped", "Trigger agent was off")
    elif rc == 0 and rd:
        job.stage("agent", "running")
        settings = job.dir / "claude-settings.json"
        settings.write_text(json.dumps(_ci("claude-sandbox").settings(target, inp.get("app") or "trio"), indent=1) + "\n")
        prompt_file, limits_file = (("agent-prompt.md", "agent-limits.md") if target == "sim"
                                    else ("agent-prompt-rooted-vnc.md", "agent-limits-rooted-vnc.md"))
        if inp.get("app") == "loop":
            prompt_file = prompt_file.replace(".md", "-loop.md")
        from . import pipeline, rounds
        # what is under test (titles, links, branches, the commits built, every PR's description) before the focus
        extra = pipeline.pr_context(rd) + extra
        focus = extra
        # whether trio-test-e2e included the watch (asked for, or decided by --devices auto)
        try:
            watch = bool(json.loads((rd / "run.json").read_text()).get("watch"))
        except (OSError, ValueError):
            watch = False

        def build_prompt() -> str:
            """One agent pass's prompt; with several pump scenarios each pass's names its round and that round's
            pump setup (harness/rounds.py)."""
            from . import cgmsim
            emulated = cgmsim.module(inp.get("cgm"))
            names = [cgmsim.smoke_note(rd) if emulated and n == emulated.NAME else n for n in sims]
            smoke_note = f", with the {' and '.join(names)} configured" if sims else ""
            more = focus + cgmsim.agent_notes(rd)      # empty but for an emulated sensor
            if inp.get("pump") == "faketandem":
                from . import faketandem
                setup = (read_json(rd / "run.json", {}).get("pump") or {}).get("setup") or inp.get("pump_setup")
                smoke_note += (", and a Tandem pump on faketandem " + ("not set up yet: you walk its setup"
                               if setup == "walk" else "already paired") + " (see below)")
                more += faketandem.agent_notes(rd) + rounds.agent_notes(rd)
            elif (inp.get("pump") or "").startswith("pod-"):
                from . import pod
                meta = read_json(rd / "run.json", {}).get("pump") or {}
                smoke_note += (f", and an {pod.MODES.get(meta.get('mode') or '', 'Omnipod')} pod on the pod emulator "
                               + ("paired and running" if meta.get("paired") else "not paired yet: you pair it in "
                                  "the app") + " (see below)")
                more += pod.agent_notes(rd)
            if inp.get("nightscout"):
                from . import nightscout
                more += nightscout.agent_notes(rd)
            more += pipeline.setup_notes(rd)
            if watch:
                more += "\n" + (REPO_ROOT / "ci" / "agent-watch.md").read_text()
            return (REPO_ROOT / "ci" / prompt_file).read_text().format(run_dir=rd, smoke_note=smoke_note, extra=more,
                                                                       minutes=inp["agent_minutes"])

        from . import daemon as D
        # The daemon holds the VNC/WDA connection outside the sandbox. Another session may already run one:
        # use it, and leave it running afterwards.
        started = False
        if not D.is_running(target):
            started = job.sh(["./trio-test-harness", "--target", target, "daemon", "start"], env)[0] == 0
        watch_started = False
        if watch and not D.is_running("watch"):
            watch_started = job.sh(["./trio-test-harness", "--target", "watch", "daemon", "start"], env)[0] == 0
        # The agent drives the device: hold its lock (another run may have taken it since the e2e step ended).
        from . import busy
        lock = busy.hold(target, f"web UI job {job.id}: agent ({job.data.get('pr') or inp['trio'] or 'dev'})",
                         on_wait=lambda h: job.note(f"waiting for {target}: {busy.describe(h)}"),
                         cancelled=lambda: job.cancelled)
        lock.__enter__()
        n_rounds = rounds.count(rd)
        arc = -1
        # the sandboxed agent reaches the devices only through these
        missing = [t for t in (target, "watch" if watch else None) if t and not D.is_running(t)]
        try:
            if missing:
                job.note(f"the {' and '.join(missing)} daemon did not start; the agent did not run (see the log)")
            for k in range(n_rounds if not missing else 0):
                if job.cancelled:
                    break
                if k:
                    # the next pump scenario, prepared out here: a new faketandem and a reinstalled app
                    job.note(f"preparing pump scenario {k + 1} of {n_rounds}")
                    if job.sh(["./trio-test-harness", "rounds", "next", "--run", str(rd)], env)[0] != 0:
                        job.note(f"pump scenario {k + 1} was not prepared; the scenarios after it did not run")
                        arc = arc or 1
                        break
                out = rd / (f"agent-summary-{k + 1}.md" if n_rounds > 1 else "agent-summary.md")
                # A known session id, so "Continue conversation" can resume it (harness/handoff.py): the last pass's.
                sid = str(uuid.uuid4())
                job.update(agent_session=sid)
                # The pass's time: from its deadline on, ci/agent-deadline.py tells the agent after every tool call
                # that time is up, and `th wait` ends there; at the hard stop job.sh ends the session.
                prompt = build_prompt()
                deadline = time.time() + inp["agent_minutes"] * 60
                stop = deadline + AGENT_GRACE_MINUTES * 60
                # TH_JOB_AGENT: the agent cannot start another job (harness/jobguard.py)
                agent_env = {**env, "TH_JOB_AGENT": "1", "TH_RUN": str(rd), "PROMPT": prompt,
                             "TH_AGENT_DEADLINE": f"{deadline:.0f}", "TH_AGENT_STOP": f"{stop:.0f}",
                             "MODEL": inp["claude_model"], "EFFORT": inp.get("claude_effort") or "",
                             "SETTINGS": str(settings), "SID": sid,
                             "LIMITS": (REPO_ROOT / "ci" / limits_file).read_text(), "OUT": str(out), "PY": py}
                rc_k, _ = job.sh(["bash", "-c",
                                  'set -o pipefail; claude -p "$PROMPT" --model "$MODEL" ${EFFORT:+--effort "$EFFORT"} --output-format stream-json --verbose '
                                  '--session-id "$SID" '
                                  '--permission-mode dontAsk --permission-prompts none --settings "$SETTINGS" '
                                  '--append-system-prompt "$LIMITS" '
                                  '--allowedTools "Bash(./trio-test-harness:*)" "Bash(./bin/th:*)" "Bash(sleep:*)" Read Glob Grep '
                                  '| "$PY" ci/agent-stream.py "$OUT"'], agent_env, timeout=stop - time.time())
                if rc_k == 0 and (over := time.time() - deadline) > 0:
                    job.note(f"the agent gave its final answer {over:.0f} s after its {inp['agent_minutes']} min, "
                             "in the wrap-up time")
                arc = rc_k if arc in (-1, 0) else arc
            if n_rounds > 1:
                rounds.combine_summaries(rd)
                from .report import Run
                rounds.settle(Run(rd), final=True)
        finally:
            # crash reports from the agent's session (the e2e step saved those before it)
            job.sh(["./trio-test-harness", "--target", target, "crashes", "--save", "--run", str(rd)], env)
            if watch:
                # the phone-watch link's evidence, whatever the agent did (a timeout included), while the device is
                # still this job's: CI's "Watch link evidence" step
                evidence_saved = _watch_evidence(job, rd, env)
            lock.__exit__(None, None, None)
            if started:
                D.stop(target)
                job.note(f"stopped the {target} daemon")
            if watch_started:
                D.stop("watch")
                job.note("stopped the watch daemon")
            _render(job, rd)
        # the later stages still run (continue-on-error, as in CI), and the job then reads failed
        job.stage("agent", "passed" if arc == 0 else "failed")
        agent_failed = arc != 0

    try:
        uses_watch = bool(rd and (read_json(rd / "run.json", {}) or {}).get("watch"))
    except (OSError, ValueError):
        uses_watch = False
    if uses_watch and not evidence_saved and not job.cancelled:
        # no agent ran (it was off, or the e2e stage failed after the watch was set up)
        _watch_evidence(job, rd, env)
        _render(job, rd)

    if inp.get("pump") == "faketandem":
        # the pump's side of the run (state, history, request log, log) into the run, as in CI
        job.sh(["./trio-test-harness", "faketandem", "stop", *(["--save", "--run", str(rd)] if rd else [])], env)
    elif (inp.get("pump") or "").startswith("pod-"):
        # the pod's side of the run (status, log) into the run, as in CI
        job.sh(["./trio-test-harness", "pod", "stop", *(["--save", "--run", str(rd)] if rd else [])], env)
    if inp.get("cgm", "simulator") != "simulator":
        job.sh(["./trio-test-harness", inp["cgm"], "stop", *(["--save", "--run", str(rd)] if rd else [])], env)
    if inp.get("nightscout"):
        # what Nightscout holds and the requests it got into the run, as in CI
        job.sh(["./trio-test-harness", "nightscout", "stop", *(["--save", "--run", str(rd)] if rd else [])], env)

    # --- highlights: a separate pass with no memory of the session picks the relevant screenshots ---
    # Without an agent nothing was tested beyond launch/setup, so there is nothing to pick (the comment has no shots).
    if rd and not job.cancelled and not inp.get("agent", True):
        job.stage("highlights", "skipped", "no agent ran")
    elif rd and not job.cancelled:
        job.stage("highlights", "running")
        prompt = (REPO_ROOT / "ci" / "highlights-prompt.md").read_text().format(run_dir=rd, extra=extra)
        if target != "sim":
            prompt = prompt.replace("on the iOS Simulator", "on a jailbroken test iPhone")
        settings = job.dir / "claude-settings-review.json"
        settings.write_text(json.dumps(_ci("claude-sandbox").settings(target), indent=1) + "\n")
        hl_env = {**env, "TH_JOB_AGENT": "1", "PROMPT": prompt, "MODEL": inp["claude_model"], "EFFORT": inp.get("claude_effort") or "",
                  "SETTINGS": str(settings), "LIMITS": (REPO_ROOT / "ci" / "review-limits.md").read_text(), "OUT": str(rd / "highlights-raw.md"), "PY": py}
        hrc, _ = job.sh(["bash", "-c",
                         'set -o pipefail; claude -p "$PROMPT" --model "$MODEL" ${EFFORT:+--effort "$EFFORT"} --output-format stream-json --verbose '
                         '--permission-mode dontAsk --permission-prompts none --settings "$SETTINGS" '
                         '--append-system-prompt "$LIMITS" --allowedTools Read Glob Grep '
                         '| "$PY" ci/agent-stream.py "$OUT"'], hl_env, timeout=600)
        if hrc == 0:
            job.sh([py, "ci/highlights.py", str(rd), str(rd / "highlights-raw.md")], env)
        _render(job, rd)
        job.stage("highlights", "passed" if hrc == 0 and (rd / "highlights.json").exists() else "failed")

    if job.cancelled:
        return
    meta = read_json(rd / "run.json", {}) if rd else {}
    job.update(status="failed" if agent_failed else (meta or {}).get("status") or ("passed" if rc == 0 else "failed"))
    if inp["post_comment"] and rd and job.data.get("pr"):
        post_comment(job, None)


def _watch_evidence(job: Job, rd: Path, env: dict) -> bool:
    """`watch evidence`: the phone-watch link's evidence into the run's watch-link/ and whether the link dropped
    (harness/watchlink.py). Never fails the job; returns whether it ran."""
    rc, out = job.sh(["./trio-test-harness", "watch", "evidence", "--run", str(rd)], env, timeout=900)
    link = next((l for l in out.splitlines() if l.startswith("link: ")), "")
    if rc != 0:
        job.note("the watch link's evidence was not saved (see the log)")
    elif link.startswith(("link: LOST", "link: NEVER")):
        job.note(f"environment problem, not the PR's: {link}")
    return rc != -1


def _render(job: Job, rd: Path) -> None:
    from .report import Run, render_html
    try:
        render_html(Run(rd))
    except (HarnessError, OSError, ValueError) as e:
        job.note(f"report.html not rendered: {e}")


def post_comment(job: Job, artifact_url: str | None) -> None:
    """`th report pr` with this Mac's gh login; the screenshots go up with `gh pr comment --attach`."""
    rd = job.run_dir()
    job.update(comment={"status": "posting", "at": _now()})
    cmd = ["./trio-test-harness", "report", "pr", job.data["pr"], "--run", str(rd)]
    if artifact_url:
        cmd += ["--artifact-url", artifact_url]
    job.note("$ " + " ".join(cmd))
    try:
        cp = subprocess.run(cmd, cwd=REPO_ROOT, env=_base_env(), capture_output=True, text=True, timeout=900)
        with open(job.log_path, "a") as fh:
            fh.write(cp.stdout + cp.stderr)
        if cp.returncode == 0:
            url = next((l for l in reversed(cp.stdout.splitlines()) if l.startswith("https://")), "")
            job.update(comment={"status": "posted", "url": url, "at": _now()})
        else:
            job.update(comment={"status": "failed", "error": (cp.stderr or cp.stdout)[-1500:], "at": _now()})
    except subprocess.TimeoutExpired:
        job.update(comment={"status": "failed", "error": "gh did not finish within 15 minutes", "at": _now()})


# ---------------- options for the form -----------------

def _xcodes() -> list[str]:
    return sorted(str(p) for p in Path("/Applications").glob("Xcode*.app"))


_OPTIONS: dict | None = None


def options() -> dict:
    global _OPTIONS
    if _OPTIONS is None:
        from . import xcode as X
        o = {"xcodes": _xcodes(), "sim_devices": [], "sim_runtimes": [], "watch_models": [],
             "pump_scenarios": [{"name": k, "summary": v} for k, v in FT_SCENARIOS.items()],
             "defaults": {"xcode": CONFIG.get("TH_XCODE_APP"), "sim_device": CONFIG.get("TH_SIM_DEVICE"),
                          "sim_runtime": CONFIG.get("TH_SIM_RUNTIME"), "watch_model": CONFIG.get("TH_WATCH_SIM_DEVICE")}}
        try:
            o["sim_devices"] = [d["name"] for d in X.list_devicetypes() if d.get("name", "").startswith("iPhone")]
            o["sim_runtimes"] = [r["name"] for r in X.list_runtimes()]
            from . import watch as WT
            o["watch_models"] = [m.split("(")[-1].rstrip(")") for m in WT.SUGGESTED_MODELS] + \
                [d["name"] for d in X.watch_devicetypes()]
        except Exception as e:  # noqa: BLE001  (no Xcode yet: free-text fields still work)
            log(f"webui: simulator options unavailable: {e}")
        _OPTIONS = o
    return _OPTIONS


# ---------------- HTTP -----------------

def _token() -> str:
    if TOKEN_FILE.exists() and (t := TOKEN_FILE.read_text().strip()):
        return t
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    t = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(t)
    TOKEN_FILE.chmod(0o600)
    return t


class Handler(BaseHTTPRequestHandler):
    server_version = "trio-test-webui"
    manager: Manager
    token: str

    def log_message(self, fmt, *args):   # quiet: only errors
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            log("webui: " + fmt % args)

    # --- helpers ---
    def _send(self, code: int, body: bytes | str, ctype: str = "application/json", headers: dict | None = None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, default=str))

    def _authed(self) -> bool:
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return COOKIE in c and secrets.compare_digest(c[COOKIE].value, self.token)

    def _job(self, jid: str) -> Job | None:
        return self.manager.jobs.get(jid)

    # --- live phone (rooted-vnc) ---
    def _vnc_ws(self):
        from . import liveview as L
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self._send(403, "cross-origin WebSocket", "text/plain")
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or self.headers.get("Upgrade", "").lower() != "websocket":
            return self._send(400, "WebSocket upgrade expected", "text/plain")
        self.protocol_version = "HTTP/1.1"      # browsers reject a 101 on HTTP/1.0
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", L.accept_key(key))
        if "binary" in [p.strip() for p in self.headers.get("Sec-WebSocket-Protocol", "").split(",")]:
            self.send_header("Sec-WebSocket-Protocol", "binary")
        self.end_headers()
        self.close_connection = True
        L.proxy(L.WebSocket(self.rfile, self.wfile))

    def _device(self, action: str, body: dict):
        """Harness buttons for the phone. Screenshots go into the job's run when a finished job is open, else into
        runs/.webui/screens/."""
        from . import liveview as L
        try:
            if action == "shot":
                job = self._job(str(body.get("job") or ""))
                rd = job.run_dir() if job and job.data.get("status") not in ACTIVE else None
                if rd:
                    from .report import Run
                    run = Run(rd)
                    path = run.shot_path("manual")
                    L.act(lambda d: d.screenshot(path))
                    note = str(body.get("note") or "").strip()[:300] or "Screenshot taken from the web UI"
                    run.log_step("manual", note, path)
                    _render(job, rd)
                    return self._json({"message": f"added to {rd.name} and report.html",
                                       "url": f"/jobs/{job.id}/screenshots/{path.name}"})
                SCREENS_DIR.mkdir(parents=True, exist_ok=True)
                path = SCREENS_DIR / f"{dt.datetime.now():%Y%m%d-%H%M%S}.png"
                L.act(lambda d: d.screenshot(path))
                return self._json({"message": f"saved {path.relative_to(REPO_ROOT)}", "url": f"/api/device/screens/{path.name}"})
            if action == "type":
                text = str(body.get("text") or "")[:500]
                if not text:
                    return self._json({"error": "nothing to type"}, 400)
                L.act(lambda d: d.type_text(text))
                return self._json({"message": f"typed {len(text)} characters"})
            if action == "launch":
                from . import apps, devices as Dv
                from .build import BuildInfo
                app = apps.get(str(body.get("app") or "trio"))
                bi = BuildInfo.load(app)
                bundle = bi.bundle_id if bi and str(bi.target).startswith("device") else \
                    app.bundle_id(CONFIG.team_for("rooted-vnc"))
                Dv.ssh_launch(bundle)
                return self._json({"message": f"launched {bundle}"})
            simple = {"home": ("home", "Home pressed"), "lock": ("power", "power pressed"),
                      "unlock": ("unlock", "unlocked"), "wake": ("wake", "woken")}
            if action in simple:
                method, msg = simple[action]
                res = L.act(lambda d: getattr(d, method)())
                if action == "unlock" and res is False:
                    return self._json({"error": "still locked (passcode screen showing); try again"}, 502)
                return self._json({"message": msg})
        except (HarnessError, OSError) as e:
            return self._json({"error": str(e)[:600]}, 502)
        return self._json({"error": f"unknown action {action}"}, 404)

    def _applogs(self, q: dict):
        """The installed app's log since the pane's last read (the log pane polls this; harness/applogs.py)."""
        from . import applogs as A
        which = (q.get("which") or ["trio"])[0]
        app = (q.get("app") or ["trio"])[0]
        target = TARGETS.get((q.get("target") or ["rooted-vnc"])[0])
        if not target or app not in ("trio", "loop") or which not in A.logs_for(app):
            return self._json({"error": "which: trio|tandem|device|watch (Loop: tandem|device), "
                                        "target: rooted-vnc|simulator, app: trio|loop"}, 400)
        try:
            res = A.tail(target, A.default_bundle(target, app), which, (q.get("cursor") or [""])[0] or None)
        except (HarnessError, OSError) as e:
            return self._json({"error": str(e)[-600:]}, 502)
        return self._json(res)

    def _continue(self, job: Job, body: dict):
        """Carry a finished run on (harness/handoff.py): local | cloud | followup."""
        rd = job.run_dir()
        if job.data.get("status") in ACTIVE:
            return self._json({"error": "wait for the run to finish"}, 409)
        if not rd:
            return self._json({"error": "this job has no run"}, 409)
        kind = str(body.get("kind") or "")
        env = _base_env()
        try:
            if kind == "local":
                mode = str(body.get("permission_mode") or "auto")
                model = str(body.get("model") or job.data["inputs"].get("claude_model") or "")
                if model and not MODEL.match(model):
                    return self._json({"error": "model: letters, digits and . : - [ ] only"}, 400)
                meta = job.continuations.start_local(job.data, rd, env, copy=bool(body.get("copy", True)),
                                                     mode=mode, model=model,
                                                     effort=job.data["inputs"].get("claude_effort") or "")
            elif kind == "cloud":
                meta = job.continuations.start_cloud(job.data, rd, env)
            elif kind == "followup":
                from . import handoff as H
                session = str(body.get("session") or H.pr_session(rd) or "")
                meta = job.continuations.send_followup(job.data, rd, env, session)
            else:
                return self._json({"error": "kind must be local, cloud or followup"}, 400)
        except HarnessError as e:
            return self._json({"error": str(e)}, 409)
        job.note(f"continue: {kind} #{meta['id']} started")
        return self._json(meta, 201)

    # --- routes ---
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/" and "token" in q:
            if secrets.compare_digest(q["token"][0], self.token):
                return self._send(303, "", "text/plain", {
                    "Location": "/", "Set-Cookie": f"{COOKIE}={self.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"})
            return self._send(403, "wrong token", "text/plain")
        if not self._authed():
            return self._send(403, "Open the URL that `trio-test-harness webui` printed (it carries ?token=...).",
                              "text/plain")
        parts = [p for p in u.path.split("/") if p]
        if u.path == "/":
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if parts == ["api", "state"]:
            jobs = sorted(self.manager.jobs.values(), key=lambda j: j.id, reverse=True)
            return self._json({"jobs": [j.public() for j in jobs[:100]]})
        if parts == ["api", "options"]:
            return self._json(options())
        if parts == ["api", "applogs"]:
            return self._applogs(q)
        if parts == ["api", "vnc", "ws"]:
            return self._vnc_ws()
        if parts == ["api", "vnc", "status"]:
            from . import daemon as D
            from . import liveview as L
            return self._json({"daemon": D.is_running("rooted-vnc"), "last_error": L.last_error})
        if len(parts) == 4 and parts[:3] == ["api", "device", "screens"] and SHOT_NAME.match(parts[3]):
            f = SCREENS_DIR / parts[3]
            if f.is_file():
                return self._send(200, f.read_bytes(), "image/png")
        if len(parts) >= 3 and parts[:2] == ["api", "jobs"] and (job := self._job(parts[2])):
            if len(parts) == 3:
                return self._json(job.public(full=True))
            if parts[3] == "log.txt":          # the whole log, for the Copy button
                data = job.log_path.read_bytes() if job.log_path.exists() else b""
                return self._send(200, data, "text/plain; charset=utf-8")
            if parts[3] == "log":
                asked = int((q.get("offset") or ["0"])[0] or 0)
                size = job.log_path.stat().st_size if job.log_path.exists() else 0
                off = max(min(asked, size), size - 512 * 1024)     # at most 512 KB per request
                with open(job.log_path, "rb") as fh:
                    fh.seek(off)
                    text = fh.read().decode(errors="replace")
                return self._json({"offset": size, "text": text, "skipped": off - min(asked, size)})
            if parts[3] == "preview":
                rd = job.run_dir()
                if not rd:
                    return self._json({"error": "no run directory"}, 404)
                from .report import Run, render_markdown
                md, files = render_markdown(Run(rd))
                return self._json({"markdown": md, "screenshots": [str(f.relative_to(rd)) for f in files]})
        if len(parts) == 3 and parts[0] == "jobs" and (job := self._job(parts[1])) and (rd := job.run_dir()):
            f = (rd / parts[2]).resolve()
            if parts[2] == "report.html" and f.is_file():
                return self._send(200, f.read_bytes(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'"})
        if (len(parts) == 4 and parts[0] == "jobs" and parts[2] == "screenshots" and SHOT_NAME.match(parts[3])
                and (job := self._job(parts[1])) and (rd := job.run_dir()) and (rd / "screenshots" / parts[3]).is_file()):
            return self._send(200, (rd / "screenshots" / parts[3]).read_bytes(), "image/png")
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._authed():
            return self._send(403, "forbidden", "text/plain")
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(415, "application/json only", "text/plain")   # no cross-site form posts
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)) or b"{}")
        except ValueError:
            return self._json({"error": "bad JSON"}, 400)
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["api", "jobs"]:
            try:
                job = self.manager.submit(body)
            except ValueError as e:     # includes ci/inputs.py's InputError
                return self._json({"error": str(e)}, 400)
            return self._json(job.public(), 201)
        if len(parts) == 3 and parts[:2] == ["api", "device"]:
            return self._device(parts[2], body)
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and (job := self._job(parts[2])):
            if parts[3] == "cancel":
                if job.data.get("status") not in ACTIVE:
                    return self._json({"error": "not running"}, 409)
                job.cancel()
                if job.data.get("status") in ("queued", "waiting"):
                    job.update(status="cancelled")
                return self._json(job.public())
            if parts[3] == "comment":
                if not job.data.get("pr"):
                    return self._json({"error": "this run has no PR (Trio branch only)"}, 409)
                if not job.run_dir():
                    return self._json({"error": "this job has no run to report"}, 409)
                if job.data.get("status") in ACTIVE:
                    return self._json({"error": "wait for the run to finish"}, 409)
                if (job.data.get("comment") or {}).get("status") == "posting":
                    return self._json({"error": "already posting"}, 409)
                url = str(body.get("artifact_url") or "").strip() or None
                if url and not re.match(r"^https://[^\s<>\"]+$", url):
                    return self._json({"error": "report link must be an https:// URL"}, 400)
                job.update(comment={"status": "posting", "at": _now()})
                threading.Thread(target=post_comment, args=(job, url), daemon=True).start()
                return self._json(job.public())
            if parts[3] == "continue":
                return self._continue(job, body)
        if (len(parts) == 6 and parts[:2] == ["api", "jobs"] and parts[3] == "continue" and parts[5] in ("stop", "remove-copy")
                and (job := self._job(parts[2]))):
            try:
                if parts[5] == "stop":
                    return self._json(job.continuations.stop(parts[4]))
                return self._json(job.continuations.remove_copy(parts[4]))
            except HarnessError as e:
                return self._json({"error": str(e)}, 409)
        return self._send(404, "not found", "text/plain")


def serve(host: str = "127.0.0.1", port: int = 8787, open_browser: bool = False, token: str | None = None) -> None:
    if token is not None and not re.match(r"^[A-Za-z0-9._~-]+$", token):
        raise HarnessError("--token: use letters, digits and . _ ~ - only (it goes into a URL and a cookie)")
    if token is not None and len(token) < 12:
        log("webui: that token is short; anyone who can reach the page could guess it")
    Handler.manager = Manager()
    Handler.token = token or _token()
    server_cls = ThreadingHTTPServer
    if ":" in host:                     # IPv6 bind address, e.g. "::"
        server_cls = type("ThreadingHTTPServerV6", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6})
    httpd = server_cls((host, port), Handler)
    local = host in ("127.0.0.1", "localhost", "::1")
    shown = [lan_ip(), "127.0.0.1"] if host in ("0.0.0.0", "", "::") else [f"[{host}]" if ":" in host else host]
    url = f"http://{shown[-1]}:{port}/?token={Handler.token}"
    if not local:
        log(f"webui: listening on {host or '0.0.0.0'}:{port}, reachable from other machines; anyone with the token URL "
            "can build, drive the phone and comment on PRs as you")
    for h in shown:
        print(f"trio-test-harness webui: http://{h}:{port}/?token={Handler.token}", flush=True)
    if open_browser:
        subprocess.run(["open", url], check=False)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for job in Handler.manager.jobs.values():
            if job.data.get("status") in ACTIVE:
                job.cancel()
        from . import liveview
        liveview.close()

