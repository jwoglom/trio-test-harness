"""`th libre3`: the simulated FreeStyle Libre 3 (harness/libre3.py has the process and the transport)."""
from __future__ import annotations

import json

from .util import HarnessError


def glucose_body(value: float, mode: str = "fixed", amplitude: float | None = None, period: float | None = None) -> dict:
    """POST /glucose's body. The model applies from the sensor's next minute; readings already made stay."""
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


def run(args, run_of=None) -> int:
    """`th libre3 <sub>` (cli.cmd_libre3). `run_of(args)` gives the run for `stop --save`."""
    from . import libre3 as L
    from .ftcli import format_value, get_field
    from .podcli import filter_log, parse_minutes
    sub = args.sub

    def show(what: str, status: dict) -> int:
        print(what)
        for line in L.summary(status):
            print("  " + line)
        return 0

    if sub in ("start", "stop"):
        from .jobguard import refuse_inside_job_agent
        refuse_inside_job_agent(f"libre3 {sub}", "the job started libre3sim outside this sandbox, where nothing started "
                                "here can serve it; `libre3 new` replaces the sensor")
    if sub == "start":
        state = L.start(age=parse_minutes(args.age), days=args.days, warmup=parse_minutes(args.warmup), keep=args.keep,
                        library=not args.no_library)
        print(json.dumps(state, indent=2))
        show("libre3sim started; start the app with `th launch`, which connects it to the sensor", L.status())
        if not state.get("dylib"):
            print("started without ImpossiBLE's library: `th launch` will not inject it")
        return 0
    if sub == "stop":
        save = run_of(args).path if args.save and run_of else None
        print("stopped" if L.stop(save_to=save) else "not running")
        return 0
    if sub == "log":
        lines = filter_log(L.log_lines(), grep=args.grep, last=args.last)
        print(len(lines) if args.count else ("\n".join(lines) or "(no matching lines)"))
        return 0
    if sub == "status":
        snapshot = L.status()
        if args.field:
            print(format_value(get_field(snapshot, args.field)))
        elif args.json:
            print(json.dumps(snapshot, indent=2))
        else:
            print("\n".join(L.summary(snapshot)))
        return 0
    if sub == "new":
        return show("a new sensor, not paired; the app still holds the one it had until you replace it there",
                    L.new_sensor(parse_minutes(args.age), args.days, parse_minutes(args.warmup)))
    if sub == "glucose":
        body = glucose_body(args.value, args.mode, args.amplitude, args.period)
        return show(f"glucose model set to {args.mode} {args.value:g}, from the sensor's next minute",
                    L.api("POST", "/glucose", body))
    if sub == "disconnect":
        return show("dropped the Bluetooth link; the sensor advertises again at once", L.api("POST", "/disconnect"))
    if sub == "out-of-range":
        if args.minutes <= 0:
            raise HarnessError("out-of-range: more than 0 minutes")
        return show(f"out of range for {args.minutes:g} min", L.api("POST", "/out-of-range", {"minutes": args.minutes}))
    if sub == "terminate":
        return show(f"ended the sensor early ({args.reason})",
                    L.api("POST", "/terminate", {"errorData": L.ENDS[args.reason]}))
    raise HarnessError(f"unknown libre3 command {sub}")


def add_parsers(sp) -> None:
    """`libre3` and its subcommands, onto th's subparsers; cli.build_parser sets the handler."""
    from .libre3 import ENDS, WEAR_DAYS

    def sensor(p) -> None:
        p.add_argument("--age", default="3h", metavar="DURATION",
                       help="how long it has been worn: 3h (default, past its warmup), 13d20h, ...; 0: still in its "
                            "applicator, so the app's scan starts it and its warmup")
        p.add_argument("--days", type=int, default=WEAR_DAYS, help="how long it lasts (default 14)")
        p.add_argument("--warmup", default="60m", metavar="DURATION", help="its warmup (default 60m)")

    st = sp.add_parser("start", help="start one for this checkout (stopping any running one); `th launch` then connects "
                                     "the app to it")
    sensor(st)
    st.add_argument("--keep", action="store_true", help="bring back the last sensor from its state file, still paired")
    st.add_argument("--no-library", action="store_true", help="without building ImpossiBLE's library (needs Xcode)")
    so = sp.add_parser("stop", help="stop it; launches no longer inject ImpossiBLE")
    so.add_argument("--save", action="store_true", help="first keep its status and log in the run"); so.add_argument("--run")
    ss = sp.add_parser("status", help="pairing, connection, age, the current glucose and its model")
    ss.add_argument("--json", action="store_true")
    ss.add_argument("--field", metavar="A.B", help="one field (connected, hasAuthKey, glucose, lifeCount, "
                                                   "glucoseMode.kind, ...); prints just the value")
    gl = sp.add_parser("glucose", help="set the glucose, in mg/dL, from the sensor's next reading (one a minute; the app "
                                       "takes about every fifth)")
    gl.add_argument("value", type=float)
    gl.add_argument("--mode", choices=["fixed", "sine", "walk"], default="fixed",
                    help="fixed (default), a sine curve around the value, or a random walk near it")
    gl.add_argument("--amplitude", type=float, help="sine: mg/dL above and below the value (default 40)")
    gl.add_argument("--period", type=float, metavar="MINUTES", help="sine: minutes a wave takes (default 240)")
    sp.add_parser("disconnect", help="drop the Bluetooth link once; the app should reconnect")
    oo = sp.add_parser("out-of-range", help="no link and no advertising for some minutes; readings missed are backfilled")
    oo.add_argument("minutes", type=float)
    te = sp.add_parser("terminate", help="end the sensor early, as a failing one does")
    te.add_argument("--reason", choices=list(ENDS), default="terminated")
    sensor(sp.add_parser("new", help="replace the sensor with a new, unpaired one (the app is not told)"))
    lg = sp.add_parser("log", help="libre3sim's own log: scans, connections, authorizations, each reading sent")
    lg.add_argument("--last", type=int, metavar="N"); lg.add_argument("--grep", metavar="REGEX", help="case-insensitive")
    lg.add_argument("--count", action="store_true", help="print only how many lines match")
