"""`trio-test-harness job run`: the web UI's job (harness/webui.py `run_job`) from the command line, with no server.

    ./trio-test-harness job run -f submodules=jwoglom/TandemKit#395 -f pump=faketandem -f pump_setup=walk
    ./trio-test-harness job run -f app=loop -f trio=next-dev -f pump=pod-dash --output /tmp/th-out

The same stages as the e2e job and a web UI job, on this machine with its harness.env, gh login and claude login:
ci/inputs.py -> trio-test-e2e -> the sandboxed agent -> the highlights review -> report.html (-> the PR comment, with
`-f post_comment=true`). It is for a program that starts runs on this Mac (osaid-review's local runs), or for a person
who wants a whole job without the page.

Inputs: `-f NAME=VALUE`, named as Combined e2e's (.github/workflows/e2e.yml, `INPUTS` here); an undeclared name is
refused, as GitHub refuses one. Booleans are true/false and `pump_scenario=none` means blank. `build_options` is the
workflow's JSON object (harness/buildoptions.py); its keys are also taken as `-f` names. An `xcode` version (26.2) means
/Applications/Xcode_26.2.app, as in the workflow. The rules are the web UI's own
(`Manager.validate`, ci/inputs.py). `--target` is simulator unless told otherwise, as in CI.

The job is an ordinary web UI job (runs/.webui/<id>/), so the web UI lists it after a restart and can Continue it, and a
web UI started meanwhile leaves it alone while this process lives. It waits for the device as a web UI job does.

`--output DIR` gets what the CI job uploads, in the same shapes: `DIR/<app>-e2e-<digits of the job id>/` (the run
directory), `DIR/report.html` and `DIR/comment.md` (written as CI's "Comment markdown" step does, with no screenshot
upload), each a real copy; and, while the job runs, `DIR/steps.json`, the job's stages in the shape of a workflow job's
steps. The exit status is 0 only when the job passed; SIGTERM or SIGINT cancels it.
"""
from __future__ import annotations

import json
import re
import shutil
import signal
import sys
import threading
from pathlib import Path

from . import buildoptions
from .util import HarnessError

# Combined e2e's workflow_dispatch inputs (.github/workflows/e2e.yml), in its order; tests/test_job_run.py holds them
# to the workflow
INPUTS = ("app", "trio", "submodules", "cherry_pick", "submodule_cherry_pick", "configuration", "skip_onboarding",
          "smoke", "cgm", "pump", "pump_setup", "pump_scenario", "pump_scenarios", "nightscout", "devices",
          "claude_model", "claude_effort", "agent_instructions", "agent_minutes", "post_comment", "build_options")
BOOLEANS = ("skip_onboarding", "smoke", "nightscout", "post_comment")
# What is in build_options was an input each before: the web UI's names, still taken from programs that use them
OLD_INPUTS = tuple(buildoptions.OPTIONS)
# Values that mean "none" in the workflow (its shell step drops them), and blank to the web UI
BLANK_WHEN = {"pump_scenario": "none", "watch_model": "default", "claude_effort": "default"}
XCODE_VERSION = re.compile(r"\d+(?:\.\d+)*")
TARGETS = ("simulator", "rooted-vnc")

# The job's stages as steps, named as the CI job's steps are
STAGE_STEPS = (
    ("e2e", "Build, install, launch, smoke (trio-test-e2e)"),
    ("agent", "Agent (Claude Code tests what the PR describes)"),
    ("highlights", "Highlights (a separate Claude pass picks the relevant screenshots)"),
)
STAGE_CONCLUSIONS = {"passed": "success", "failed": "failure", "skipped": "skipped", "interrupted": "cancelled",
                     "cancelled": "cancelled"}
POLL_SECONDS = 3.0


def parse_fields(pairs: list[str] | None) -> dict[str, str]:
    """`-f NAME=VALUE` pairs -> {name: value}. Refuses an undeclared name, a pair without "=", a name given twice."""
    out: dict[str, str] = {}
    for pair in pairs or ():
        name, sep, value = pair.partition("=")
        name = name.strip()
        if not sep:
            raise HarnessError(f"job run: -f {pair!r}: use NAME=VALUE")
        if name not in INPUTS + OLD_INPUTS:
            raise HarnessError(f"job run: -f {name}: not an input of the e2e job (inputs: {', '.join(INPUTS)})")
        if name in out:
            raise HarnessError(f"job run: -f {name} given twice")
        out[name] = value
    return out


def _boolean(name: str, value: str) -> bool:
    v = value.strip().lower()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no", ""):
        return False
    raise HarnessError(f"job run: -f {name}={value}: use true or false")


def form(fields: dict[str, str], target: str = "simulator") -> dict:
    """The web UI's form from the workflow's inputs: booleans as booleans, the workflow's "none" values blank, an Xcode
    version as its app's path. Inputs not given are left out, so the web UI's defaults apply."""
    if target not in TARGETS:
        raise HarnessError(f"job run: --target {target}: use {' or '.join(TARGETS)}")
    out: dict = {"target": target}
    fields = dict(fields)
    try:
        options = buildoptions.parse(fields.pop("build_options", ""))
        buildoptions.check_emulators(options, fields.get("pump", ""), fields.get("cgm", ""))
    except buildoptions.BuildOptionsError as e:
        raise HarnessError(f"job run: {e}") from None
    twice = sorted(set(options) & set(fields))
    if twice:
        raise HarnessError(f"job run: {', '.join(twice)} given in build_options and on its own")
    fields.update(options)
    for name, value in fields.items():
        if name in BOOLEANS:
            out[name] = _boolean(name, value)
        elif BLANK_WHEN.get(name) == value.strip():
            out[name] = ""
        elif name == "xcode" and XCODE_VERSION.fullmatch(value.strip()):
            out[name] = f"/Applications/Xcode_{value.strip()}.app"
        else:
            out[name] = value
    return out


def job_digits(job_id: str) -> str:
    """The job id's digits (20261129-173210 -> 20261129173210), the number in the run's artifact name."""
    return re.sub(r"\D", "", job_id) or "0"


def artifact_name(job) -> str:
    return f"{job.data['inputs'].get('app') or 'trio'}-e2e-{job_digits(job.id)}"


# ---------------- steps.json ----------------

def _stage_step(name: str, stage: dict | None, ended: bool, cancelled: bool) -> dict:
    status = (stage or {}).get("status")
    if status == "running":
        if cancelled:
            return {"name": name, "status": "completed", "conclusion": "cancelled"}
        return {"name": name, "status": "in_progress", "conclusion": None}
    if status in STAGE_CONCLUSIONS:
        conclusion = STAGE_CONCLUSIONS[status]
        if cancelled and conclusion == "failure":
            conclusion = "cancelled"
        return {"name": name, "status": "completed", "conclusion": conclusion}
    if ended:     # never reached
        return {"name": name, "status": "completed", "conclusion": "cancelled" if cancelled else "skipped"}
    return {"name": name, "status": "queued", "conclusion": None}


def steps(job, ended: bool = False) -> list[dict]:
    """The job's stages as a workflow job's steps (name, status, conclusion). trio-test-e2e's own stages (checkout,
    build, ...), as far as its log has reached, follow its step. `ended`: the job is over, so a stage it never reached
    is skipped (cancelled, if the job was)."""
    data = job.data
    stages = data.get("stages") or {}
    cancelled = bool(getattr(job, "cancelled", False)) or data.get("status") == "cancelled"
    out: list[dict] = []
    for key, name in STAGE_STEPS:
        stage = stages.get(key)
        out.append(_stage_step(name, stage, ended, cancelled))
        if key != "e2e":
            continue
        seen = list(job.e2e_steps()) if stage else []
        e2e_status = (stage or {}).get("status")
        for i, sub in enumerate(seen):
            last = i == len(seen) - 1
            if not last:
                out.append({"name": f"trio-test-e2e: {sub}", "status": "completed", "conclusion": "success"})
            elif e2e_status == "running" and not cancelled:
                out.append({"name": f"trio-test-e2e: {sub}", "status": "in_progress", "conclusion": None})
            else:
                conclusion = {"passed": "success", "failed": "failure"}.get(e2e_status, "cancelled")
                if cancelled and conclusion != "success":
                    conclusion = "cancelled"
                out.append({"name": f"trio-test-e2e: {sub}", "status": "completed", "conclusion": conclusion})
    comment = data.get("comment")
    if (data.get("inputs") or {}).get("post_comment"):
        state = (comment or {}).get("status")
        if state == "posting":
            out.append({"name": "PR comment", "status": "in_progress", "conclusion": None})
        elif state == "posted":
            out.append({"name": "PR comment", "status": "completed", "conclusion": "success"})
        elif state:
            out.append({"name": "PR comment", "status": "completed", "conclusion": "failure"})
        else:
            out.append(_stage_step("PR comment", None, ended, cancelled))
    return out


def write_steps(out_dir: Path, job, ended: bool = False) -> None:
    """DIR/steps.json, replaced whole (written aside, then renamed), so a reader never sees half of it."""
    path = out_dir / "steps.json"
    tmp = out_dir / "steps.json.tmp"
    tmp.write_text(json.dumps({"steps": steps(job, ended)}, indent=1) + "\n")
    tmp.replace(path)


# ---------------- artifacts ----------------

def write_comment(rd: Path) -> None:
    """The run's comment.md as CI's "Comment markdown" step writes it (`report comment-md`), when the run has none, with
    no screenshot upload: nothing goes to GitHub unless the comment was asked for."""
    if (rd / "comment.md").is_file() and (rd / "comment.md").stat().st_size:
        return
    from .report import Run, render_markdown, write_comment_file
    run = Run(rd)
    md, files = render_markdown(run)
    write_comment_file(run, md, files, {})


def _no_hidden(_dir: str, names: list[str]) -> list[str]:
    # upload-artifact leaves hidden files out of a directory unless told otherwise
    return [n for n in names if n.startswith(".")]


def write_artifacts(out_dir: Path, job, note=print) -> list[Path]:
    """What the CI job uploads, as far as the run got: the run directory as DIR/<app>-e2e-<digits>/, and report.html and
    comment.md on their own. Real copies; a symlink in the run is copied as what it points to, a dangling one left
    out."""
    rd = job.run_dir()
    if rd is None:
        return []
    try:
        write_comment(rd)
    except (HarnessError, OSError, ValueError) as e:
        note(f"job run: comment.md not written: {e}")
    written: list[Path] = []
    run_copy = out_dir / artifact_name(job)
    if run_copy.exists():
        shutil.rmtree(run_copy)
    shutil.copytree(rd, run_copy, symlinks=False, ignore=_no_hidden, ignore_dangling_symlinks=True)
    written.append(run_copy)
    for name in ("report.html", "comment.md"):
        src = rd / name
        if src.is_file():
            shutil.copyfile(src, out_dir / name)
            written.append(out_dir / name)
    return written


# ---------------- running ----------------

def _start_job(fields: dict[str, str], target: str):
    from . import webui
    try:
        return webui.create_job(form(fields, target))
    except ValueError as e:     # the web UI's validation and ci/inputs.py's InputError
        raise HarnessError(f"job run: {e}") from None


def _execute(job) -> None:
    """The web UI worker's part for one job (Manager._worker): wait for the device, run it, settle its status."""
    from . import webui
    try:
        webui.Manager._wait_for_others(job)
        if not job.cancelled:
            job.update(status="running", started=webui._now())
            webui.run_job(job)
    except Exception as e:  # noqa: BLE001  (as the web UI's worker: the job reads failed, with the error)
        job.note(f"job run error: {type(e).__name__}: {e}")
        job.update(status="failed", error=str(e))
    if job.cancelled:
        job.update(status="cancelled")
    job.update(finished=webui._now())


def run(fields: dict[str, str], target: str = "simulator", output: Path | None = None) -> int:
    job = _start_job(fields, target)
    print(f"job: {job.dir}", flush=True)
    out_dir = None
    if output is not None:
        out_dir = Path(output).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        write_steps(out_dir, job)

    def stop(signum, _frame):
        job.note(f"job run: {signal.Signals(signum).name}: cancelling")
        job.cancel()

    previous = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
    worker = threading.Thread(target=_execute, args=(job,), daemon=True, name="job-run")
    worker.start()
    try:
        # the main thread takes the signals; the job runs in the worker, so a cancel never waits on its own process
        while worker.is_alive():
            worker.join(POLL_SECONDS)
            if out_dir is not None:
                try:
                    write_steps(out_dir, job)
                except OSError as e:
                    print(f"job run: steps.json not written: {e}", file=sys.stderr)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
    rd = job.run_dir()
    if rd:
        print(f"run: {rd}", flush=True)
    if out_dir is not None:
        for path in write_artifacts(out_dir, job, note=lambda m: print(m, file=sys.stderr)):
            print(f"artifact: {path}", flush=True)
        write_steps(out_dir, job, ended=True)
    status = job.data.get("status") or "failed"
    if status != "passed":
        why = job.data.get("error") or f"the job ended {status}"
        print(f"job run: {why} (log: {job.log_path})", file=sys.stderr)
        return 1
    return 0


def main(args) -> int:
    from .jobguard import refuse_inside_job_agent
    refuse_inside_job_agent("trio-test-harness job run")
    fields = parse_fields(args.field)
    return run(fields, job_target(args.target), Path(args.output) if args.output else None)


def job_target(given: str | None) -> str:
    """The global --target as a job's target: simulator unless rooted-vnc (or its alias) was asked for. $TH_TARGET is
    not read: a job runs where it was told, as CI's does."""
    from .cli import TARGET_ALIASES
    t = TARGET_ALIASES.get((given or "simulator").lower())
    if t == "sim":
        return "simulator"
    if t == "rooted-vnc":
        return "rooted-vnc"
    raise HarnessError(f"job run: --target {given}: use simulator or rooted-vnc")

