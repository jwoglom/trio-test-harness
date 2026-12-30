"""What `th libre3` and `th g7` (harness/libre3cli.py, harness/g7cli.py) have in common: the subcommands that do the same
for either sensor. `M` is the sensor's module (harness/cgmsim.py)."""
from __future__ import annotations

import json

from .util import HarnessError


def glucose_body(value: float, mode: str = "fixed", amplitude: float | None = None, period: float | None = None) -> dict:
    """POST /glucose's body, the same for both. The model applies from the sensor's next reading; those made already stay."""
    from .libre3 import GLUCOSE_RANGE
    lo, hi = GLUCOSE_RANGE
    if not lo <= value <= hi:
        raise HarnessError(f"glucose: {lo} to {hi} mg/dL, the sensor's range")
    if mode != "sine":
        if amplitude is not None or period is not None:
            raise HarnessError("glucose: --amplitude and --period are for --mode sine")
        return {"kind": mode, "value": value}
    amplitude, period = 40 if amplitude is None else amplitude, 240 if period is None else period
    if amplitude < 0 or period <= 0:
        raise HarnessError("glucose: --amplitude is 0 or more, --period more than 0 minutes")
    return {"kind": "sine", "value": value, "amplitude": amplitude, "periodMinutes": period}


def show(M, what: str, status: dict) -> int:
    print(what)
    for line in M.summary(status):
        print("  " + line)
    return 0


def refuse_in_job(M, sub: str) -> None:
    from .jobguard import refuse_inside_job_agent
    refuse_inside_job_agent(f"{M.KIND} {sub}", f"the job started {M.SIM} outside this sandbox, where nothing started "
                            f"here can serve it; `{M.KIND} new` replaces the sensor")


def started(M, state: dict) -> int:
    print(json.dumps(state, indent=2))
    show(M, f"{M.SIM} started; start the app with `th launch`, which connects it to the sensor", M.status())
    if not state.get("dylib"):
        print("started without ImpossiBLE's library: `th launch` will not inject it")
    return 0


def stop(M, args, run_of=None) -> int:
    save = run_of(args).path if args.save and run_of else None
    print("stopped" if M.stop(save_to=save) else "not running")
    return 0


def print_log(lines: list[str], args) -> int:
    from .podcli import filter_log
    lines = filter_log(lines, grep=args.grep, last=args.last)
    print(len(lines) if args.count else ("\n".join(lines) or "(no matching lines)"))
    return 0


def status(M, args) -> int:
    from .ftcli import format_value, get_field
    snapshot = M.status()
    if args.field:
        print(format_value(get_field(snapshot, args.field)))
    elif args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        print("\n".join(M.summary(snapshot)))
    return 0


# ---------------- parsers -----------------

def add_start_options(st) -> None:
    st.add_argument("--keep", action="store_true", help="bring back the last sensor from its state file, still paired")
    st.add_argument("--no-library", action="store_true", help="without building ImpossiBLE's library (needs Xcode)")


def add_stop(sp, what: str) -> None:
    so = sp.add_parser("stop", help="stop it; launches no longer inject ImpossiBLE")
    so.add_argument("--save", action="store_true", help=f"first keep its {what} in the run"); so.add_argument("--run")


def add_status(sp, what: str, fields: str) -> None:
    ss = sp.add_parser("status", help=what)
    ss.add_argument("--json", action="store_true")
    ss.add_argument("--field", metavar="A.B", help=f"one field ({fields}, ...); prints just the value")


def add_glucose(sp, when: str) -> None:
    gl = sp.add_parser("glucose", help=f"set the glucose, in mg/dL, from the sensor's next reading ({when})")
    gl.add_argument("value", type=float)
    gl.add_argument("--mode", choices=["fixed", "sine", "walk"], default="fixed",
                    help="fixed (default), a sine curve around the value, or a random walk near it")
    gl.add_argument("--amplitude", type=float, help="sine: mg/dL above and below the value (default 40)")
    gl.add_argument("--period", type=float, metavar="MINUTES", help="sine: minutes a wave takes (default 240)")


def add_log(sp, what: str):
    lg = sp.add_parser("log", help=what)
    lg.add_argument("--last", type=int, metavar="N"); lg.add_argument("--grep", metavar="REGEX", help="case-insensitive")
    lg.add_argument("--count", action="store_true", help="print only how many lines match")
    return lg
