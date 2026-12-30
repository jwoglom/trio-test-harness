"""`th g7`: the simulated Dexcom G7 (harness/g7.py has the process and the transport)."""
from __future__ import annotations

import json

from . import cgmcli as C
from .util import HarnessError

# th g7 bond ACTION -> POST /bond, for the phone (display type 2)
BONDS = {
    "accept": ({"displayAcceptsBond": 2}, "tapped Pair on the phone's prompt"),
    "sensor-loses": ({"sensorLosesBond": 2}, "the sensor lost its half of the bond: the app's connects fail until the "
                                             "phone forgets the sensor (`bond phone-forgets`)"),
    "phone-forgets": ({"displayForgetsBond": 2}, "the phone forgot the sensor (Forget This Device): it has to bond again"),
    "off": ({"mode": "off"}, "pairing requests are accepted at once"),
    "refuse": ({"mode": "refuse"}, "pairing requests are refused, as by an iPhone whose app is not in front"),
    "ask": ({"mode": "ask"}, "a pairing request waits about 30 s for `bond accept`"),
}


def run(args, run_of=None) -> int:
    """`th g7 <sub>` (cli.cmd_g7). `run_of(args)` gives the run for `stop --save`."""
    from . import g7 as G
    from .podcli import parse_minutes
    sub = args.sub

    if sub in ("start", "stop"):
        C.refuse_in_job(G, sub)
    if sub in ("start", "new"):
        sensor = dict(age=parse_minutes(args.age), days=args.days, model=args.model,
                      warmup=None if args.warmup is None else parse_minutes(args.warmup))
    if sub == "start":
        return C.started(G, G.start(**sensor, keep=args.keep, library=not args.no_library))
    if sub == "stop":
        return C.stop(G, args, run_of)
    if sub == "log":
        return C.print_log(G.log_lines(raw=args.raw), args)
    if sub == "status":
        return C.status(G, args)
    if sub == "readings":
        rows = G.readings()[-args.last:]
        print(json.dumps(rows, indent=2) if args.json else "\n".join(G.reading_lines(rows)) if rows else "(no readings)")
        return 0
    if sub == "new":
        return C.show(G, "a new sensor, not paired; the app still holds the one it had until you replace it there",
                      G.new_sensor(**sensor))
    if sub == "glucose":
        body = C.glucose_body(args.value, args.mode, args.amplitude, args.period)
        return C.show(G, f"glucose model set to {args.mode} {args.value:g}, from the sensor's next reading",
                      G.api("POST", "/glucose", body))
    if sub == "out-of-range":
        if args.minutes < 0:
            raise HarnessError("out-of-range: 0 minutes (back now) or more")
        return C.show(G, f"out of range for {args.minutes:g} min" if args.minutes else "back in range",
                      G.out_of_range(args.minutes))
    if sub == "forget":
        return C.show(G, "the sensor dropped the app's key and bond; the app pairs again with the code it has, by itself",
                      G.api("POST", "/forget"))
    if sub == "bond":
        body, what = BONDS[args.action]
        return C.show(G, what, G.api("POST", "/bond", body))
    if sub == "state":
        return C.show(G, f"the sensor's next readings report the state {args.state}", G.set_state(args.state))
    if sub == "terminate":
        return C.show(G, f"ended the sensor ({args.reason}): its next readings say so", G.set_state(args.reason))
    raise HarnessError(f"unknown g7 command {sub}")


def add_parsers(sp) -> None:
    """`g7` and its subcommands, onto th's subparsers; cli.build_parser sets the handler."""
    from .g7 import ENDS, MODELS, STATES

    def sensor(p) -> None:
        p.add_argument("--age", default="3h", metavar="DURATION",
                       help="how long ago it was inserted: 3h (default, past its warmup), 0 (its warmup begins now), "
                            "9d23h30m (its lifetime ends in half an hour), 10d11h50m (its session does), ...")
        p.add_argument("--days", type=int, choices=[10, 15], help="how long it lasts, before 12 h of grace (default: 10; "
                                                                  "a Stelo 15)")
        p.add_argument("--warmup", metavar="DURATION", help="its warmup (default 27m, or 62m for a 15-day one)")
        p.add_argument("--model", choices=list(MODELS), default="g7", help="g7 (default), oneplus (ONE+) or stelo")

    st = sp.add_parser("start", help="start one for this checkout (stopping any running one), with the code and serial "
                                     "the app's scan finds; `th launch` then connects the app to it")
    sensor(st)
    C.add_start_options(st)
    C.add_stop(sp, "status, log and readings")
    C.add_status(sp, "pairing, the last reading the app collected, age, the glucose model",
                 "latest.glucose, code, slots.2.lastSeen, glucoseMode.kind")
    rd = sp.add_parser("readings", help="the sensor's readings, each with its time and how the app got it: live, by "
                                        "backfill, or not at all")
    rd.add_argument("--last", type=int, default=12, metavar="N", help="default 12, an hour")
    rd.add_argument("--json", action="store_true")
    C.add_glucose(sp, "one every 5 minutes")
    oo = sp.add_parser("out-of-range", help="off the air for some minutes; readings go on, and the app backfills what it "
                                            "missed. 0: back now")
    oo.add_argument("minutes", type=float)
    sp.add_parser("forget", help="the sensor drops the app's key and bond, so the app has to pair again")
    bo = sp.add_parser("bond", help="the Bluetooth bond: lose either side's half, or how the phone answers a request")
    bo.add_argument("action", choices=list(BONDS))
    sa = sp.add_parser("state", help="the algorithm state its next readings report instead of a glucose; ok: back to normal")
    sa.add_argument("state", choices=list(STATES))
    te = sp.add_parser("terminate", help="end the sensor: it failed, expired, or its session ended")
    te.add_argument("--reason", choices=ENDS, default="failed")
    sensor(sp.add_parser("new", help="replace the sensor with a new, unpaired one (the app is not told). Once the app "
                                     "has paired one, the new one's code has to be typed: `status` shows it"))
    lg = C.add_log(sp, "g7sim's own log: connections, key exchange, each reading made and backfilled")
    lg.add_argument("--raw", action="store_true", help="also the bytes of every message sent to the app")
