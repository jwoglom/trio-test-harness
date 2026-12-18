"""Write the Claude Code settings the CI agent runs under (sandbox, permissions, the deadline hook), with this job's paths.

    python ci/claude-sandbox.py OUT.json [TARGET] [APP]   # TARGET: sim (default) or rooted-vnc (`th webui`)
                                                          # APP (trio | loop): the app the agent may change the data of

The agent may only run the harness CLI (plus sleep) through Bash; `--permission-mode dontAsk` and
`--permission-prompts none` deny everything else, and the file tools cannot read outside the working
directories. On top of that, macOS's sandbox (Seatbelt) confines those commands: no network at all,
writes only into the run folders and the temp folders (and, with APP on the simulator, that installed app's own data and app group
containers, for `th db`: harness/appdb.py), reads outside the checkout only of those and of the Python install the
venv runs on, and the harness daemons' Unix sockets (the simulator's, and with
it the paired watch's). The daemon is started
outside the sandbox before the agent (it holds the simulator and WebDriverAgent connections, which a
sandboxed process cannot reach), so the agent can do exactly what the daemon's driver exposes.
See https://code.claude.com/docs/en/sandboxing.
"""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HARNESS))
from harness.config import daemon_socket  # noqa: E402  (the sockets' path is the harness's to choose)

# After every tool call, once the pass's time is up (TH_AGENT_DEADLINE), tells the agent to wrap up; silent before it
# and in a session with no deadline (ci/agent-deadline.py).
DEADLINE_HOOK = f"{shlex.quote(sys.executable)} {shlex.quote(str(HARNESS / 'ci' / 'agent-deadline.py'))}"


def temp_dirs() -> list[str]:
    """The temp folders the harness may always use (its daemon sockets live in /tmp): the real /tmp, the user's
    $TMPDIR and, on a runner, $RUNNER_TEMP, each resolved, as Seatbelt matches resolved paths."""
    import os
    import tempfile
    dirs = ["/tmp", tempfile.gettempdir(), os.environ.get("TMPDIR", ""), os.environ.get("RUNNER_TEMP", "")]
    out: list[str] = []
    for d in dirs:
        if d and os.path.isdir(d) and (r := os.path.realpath(d)) not in out:
            out.append(r)
    return out


def python_dirs() -> list[str]:
    """The Python install the harness's venv runs on, so that sandboxed harness commands can start `.venv/bin/python`.

    The venv's python is a symlink out of the checkout. On a worker with a uv-managed Python (`uv python install`, or
    one a `uv tool install --python` downloaded) that is under ~/.local/share/uv/python, and the sandbox takes reads of
    /Users away (blockReadsOutsideWorkingDirectories), so every harness command fails its "virtualenv missing" check.
    Read only, and only that install: the folder named by .venv/pyvenv.cfg's `home` (uv links it through a
    minor-version folder, cpython-3.12-macos-...) and the folder it resolves to (cpython-3.12.N-macos-...), as Seatbelt
    matches resolved paths. Without a venv, the Python running this."""
    import os
    home = ""
    cfg = HARNESS / ".venv" / "pyvenv.cfg"
    if cfg.is_file():
        for line in cfg.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home":
                home = value.strip()
    prefix = str(Path(home).parent) if home else sys.base_prefix
    out: list[str] = []
    for d in (prefix, os.path.realpath(prefix)):
        if d and os.path.isdir(d) and d not in out:
            out.append(d)
    return out


def settings(target: str = "sim", app: str | None = None) -> dict:
    """`app`: let the harness write that app's simulator containers (its database), looked up now, so the app must
    already be installed. Leave it out for passes that only read the run (highlights)."""
    network = {
        # the apps' documentation only (`th docs`: Trio's, LoopDocs), so the agent can look up where settings live
        "allowedDomains": ["triodocs.org", "loopkit.github.io"],
        "strictAllowlist": True,
        # on the simulator also the paired watch's daemon (`--devices phone+watch`); its socket exists only while it runs
        "allowUnixSockets": [str(daemon_socket(t)) for t in ((target, "watch") if target == "sim" else (target,))],
    }
    app_dirs: list[str] = []
    if target == "sim":
        # read-only simctl queries (`th sim list`); managing the simulator needs writes it does not get
        network["allowMachLookup"] = ["com.apple.coresimulator.*", "com.apple.CoreSimulator.*"]
        if app:
            sys.path.insert(0, str(HARNESS))
            from harness import appdb
            app_dirs = appdb.sandbox_paths(app)
    return {
        # Read, Glob and Grep refuse paths outside the working directories in every mode (Claude Code >= 2.1.257);
        # without it, `-p` runs read outside them unasked.
        # A job's agent is one `claude -p` session: once it stops to wait for a wakeup, a monitor or a cron, nothing
        # resumes it and the run ends there. It waits with `./trio-test-harness wait N` instead.
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "deny": ["ScheduleWakeup", "Monitor", "CronCreate", "RemoteTrigger"]},
        # `th wait` (at most WAIT_MAX in harness/cli.py) must finish inside one Bash call; the default is 2 minutes
        "env": {"BASH_DEFAULT_TIMEOUT_MS": "300000"},
        # a failed tool call too: past the deadline, every result carries the note
        "hooks": {event: [{"matcher": "*", "hooks": [{"type": "command", "command": DEADLINE_HOOK, "timeout": 10}]}]
                  for event in ("PostToolUse", "PostToolUseFailure")},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,          # a missing sandbox is an error, not an unsandboxed run
            "allowUnsandboxedCommands": False,  # no dangerouslyDisableSandbox retries
            "autoAllowBashIfSandboxed": False,  # --allowedTools stays the gate for what may run
            "excludedCommands": [],
            "filesystem": {
                "allowWrite": [str(HARNESS / "runs"), str(HARNESS / "build"), *temp_dirs(), *app_dirs],
                # blockReadsOutsideWorkingDirectories also takes reads of /Users away from sandboxed commands, and
                # allowWrite does not give them back; the file tools still cannot read these. The venv's Python
                # install too, or no harness command starts (python_dirs()).
                "allowRead": [*temp_dirs(), *app_dirs, *python_dirs()],
            },
            "network": network,
        },
    }


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(settings(sys.argv[2] if len(sys.argv) > 2 else "sim",
                                                     sys.argv[3] if len(sys.argv) > 3 else None), indent=1) + "\n")
