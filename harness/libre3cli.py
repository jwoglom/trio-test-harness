"""`th libre3`: the simulated FreeStyle Libre 3 (harness/libre3.py has the process and the transport)."""
from __future__ import annotations

from . import cgmcli as C
from .cgmcli import glucose_body
from .util import HarnessError


def run(args, run_of=None) -> int:
    """`th libre3 <sub>` (cli.cmd_libre3). `run_of(args)` gives the run for `stop --save`."""
    from . import libre3 as L
    from .podcli import parse_minutes
    sub = args.sub

    def show(what: str, status: dict) -> int:
        return C.show(L, what, status)

    if sub in ("start", "stop"):
        C.refuse_in_job(L, sub)
    if sub == "start":
        return C.started(L, L.start(age=parse_minutes(args.age), days=args.days, warmup=parse_minutes(args.warmup),
                                    keep=args.keep, library=not args.no_library))
    if sub == "stop":
        return C.stop(L, args, run_of)
    if sub == "log":
        return C.print_log(L.log_lines(), args)
    if sub == "status":
        return C.status(L, args)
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
    C.add_start_options(st)
    C.add_stop(sp, "status and log")
    C.add_status(sp, "pairing, connection, age, the current glucose and its model",
                 "connected, hasAuthKey, glucose, lifeCount, glucoseMode.kind")
    C.add_glucose(sp, "one a minute; the app takes about every fifth")
    sp.add_parser("disconnect", help="drop the Bluetooth link once; the app should reconnect")
    oo = sp.add_parser("out-of-range", help="no link and no advertising for some minutes; readings missed are backfilled")
    oo.add_argument("minutes", type=float)
    te = sp.add_parser("terminate", help="end the sensor early, as a failing one does")
    te.add_argument("--reason", choices=list(ENDS), default="terminated")
    sensor(sp.add_parser("new", help="replace the sensor with a new, unpaired one (the app is not told)"))
    C.add_log(sp, "libre3sim's own log: scans, connections, authorizations, each reading sent")
