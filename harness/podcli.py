"""`th pod`: the simulated Omnipod (harness/pod.py has the process and the transport).

The pod's control panel API is small, `GET /status` and `POST /command`, so each typed subcommand is one command
built by a pure function (tests need no pod), sent through `pod.api` (the sim daemon when one runs, which is how the
CI agent's sandbox reaches the pod) and answered with the pod's status afterwards. `pod api` and `pod command` reach
anything without a wrapper.
"""
from __future__ import annotations

import json
import re

from .util import HarnessError

COMMANDS = ("changeReservoir", "setActiveTime", "setAlerts", "setFault", "crashNextCommand", "ignoreNextMessages",
            "hangUpOnNextMessages", "failNextConnects")
MAX_ACTIVE_MINUTES = 100 * 60      # the pod's own limit; a pod expires at 72 h and stops at 80 h
ANSI = re.compile(r"\x1b\[[0-9;]*m")


# ---------------- request builders -----------------

def parse_minutes(text: str) -> float:
    """A duration as minutes: 71h30m, 4300m, 3d, 2d23h, 71.5h, or a bare number of minutes."""
    t = text.strip().lower().replace(" ", "")
    if re.fullmatch(r"\d+", t):
        return float(t)
    parts = re.findall(r"(\d+(?:\.\d+)?)([dhm])", t)
    if not parts or "".join(n + u for n, u in parts) != t:
        raise HarnessError(f"age {text!r}: use hours and minutes, e.g. 71h30m, 79h, 3d, 4300m")
    return sum(float(n) * {"d": 1440, "h": 60, "m": 1}[u] for n, u in parts)


def parse_age(text: str) -> int:
    """A pod age as minutes."""
    minutes = parse_minutes(text)
    if not 0 <= minutes <= MAX_ACTIVE_MINUTES:
        raise HarnessError(f"age {text!r}: the pod takes 0 to {MAX_ACTIVE_MINUTES // 60} h")
    return int(round(minutes))


def alerts_mask(slots: list[str], mask: int | None = None) -> int:
    """The alert slot mask for slot names (low-reservoir), slot numbers (4), `clear`, or --mask."""
    from .pod import ALERT_SLOTS
    if mask is not None:
        if slots:
            raise HarnessError("alerts: give slots or --mask, not both")
        if not 0 <= mask <= 255:
            raise HarnessError("alerts --mask: 0 to 255 (bit n is slot n)")
        return mask
    if not slots:
        raise HarnessError(f"alerts: name the slots to raise ({', '.join(ALERT_SLOTS)}; or 0-7), or `clear`")
    if [s.lower() for s in slots] == ["clear"]:
        return 0
    out = 0
    for s in slots:
        key = s.strip().lower().replace("_", "-")
        if key in ALERT_SLOTS:
            out |= 1 << ALERT_SLOTS.index(key)
        elif re.fullmatch(r"[0-7]", key):
            out |= 1 << int(key)
        else:
            raise HarnessError(f"alerts: unknown slot {s!r} ({', '.join(ALERT_SLOTS)}; or 0-7)")
    return out


def fault_code(text: str) -> int:
    """A fault code from a name (occlusion), a number (20, 0x14) or `clear` (0)."""
    from .pod import FAULTS
    key = text.strip().lower().replace("_", "-")
    if key == "clear":
        return 0
    if key in FAULTS:
        return FAULTS[key]
    if not re.fullmatch(r"0x[0-9a-f]{1,2}|\d{1,3}", key):
        raise HarnessError(f"fault {text!r}: a code (0x14, 20) or one of {', '.join(FAULTS)}; `clear` clears it")
    code = int(key, 0)
    if not 0 <= code <= 255:
        raise HarnessError(f"fault {text!r}: 0 to 255")
    return code


def command_body(name: str, value: float | None = None, **extra) -> dict:
    if name not in COMMANDS:
        raise HarnessError(f"unknown pod command {name!r} ({', '.join(COMMANDS)})")
    body: dict = {"command": name, **{k: v for k, v in extra.items() if v is not None}}
    if value is not None:
        body["value"] = value
    return body


def typed_command(args) -> tuple[dict, str]:
    """(POST /command body, what it does) for a typed subcommand."""
    sub = args.sub
    if sub == "reservoir":
        if not 0 <= args.units <= 200:
            raise HarnessError("reservoir: 0 to 200 U (a pod reports 50+ U as \"above 50\")")
        return command_body("changeReservoir", args.units), f"reservoir set to {args.units:g} U"
    if sub == "age":
        minutes = parse_age(args.age)
        return command_body("setActiveTime", minutes), f"pod age set to {minutes // 60} h {minutes % 60} min"
    if sub == "alerts":
        from .pod import alert_names
        mask = alerts_mask(args.slots, args.mask)
        return command_body("setAlerts", mask), ("alerts cleared" if not mask else
                                                f"alerts raised: {', '.join(alert_names(mask))} (mask 0x{mask:02X})")
    if sub == "fault":
        from .pod import fault_text
        code = fault_code(args.code)
        return command_body("setFault", code), ("fault cleared (the app treats a fault as final: relaunch it before "
                                               "testing another)" if not code else f"fault {fault_text(code)} triggered")
    if sub == "crash":
        return (command_body("crashNextCommand", beforeProcessing=args.when == "before"),
                f"the pod will crash {args.when} processing the next command, and come back with its state")
    if sub == "ignore":
        return command_body("ignoreNextMessages", args.count), f"the next {args.count} message(s) go unanswered, the link staying up"
    if sub == "hangup":
        return (command_body("hangUpOnNextMessages", args.count, afterAnswering=True if args.after_answering else None),
                f"the pod hangs up on the next {args.count} message(s), "
                + ("after answering each" if args.after_answering else "without answering"))
    if sub == "fail-connects":
        return (command_body("failNextConnects", args.count, hangUpAfter=args.hang_up_after),
                f"the next {args.count} connect(s) fail at service discovery")
    raise HarnessError(f"unknown pod command {sub}")


def parse_extra(items: list[str]) -> dict:
    """KEY=VALUE pairs for `pod command`; each value is JSON when it parses (true, 7), else text."""
    out: dict = {}
    for item in items:
        key, eq, raw = item.partition("=")
        if not eq or not key:
            raise HarnessError(f"command: {item!r} is not KEY=VALUE")
        try:
            out[key] = json.loads(raw)
        except ValueError:
            out[key] = raw
    return out


def filter_log(lines: list[str], *, grep: str | None = None, last: int | None = None, supervisor: bool = False) -> list[str]:
    from .pod import MARK
    out = [ANSI.sub("", l) for l in lines]
    if supervisor:
        out = [l for l in out if l.startswith(MARK)]
    if grep:
        rx = re.compile(grep, re.I)
        out = [l for l in out if rx.search(l)]
    return out[-last:] if last else out


# ---------------- running them -----------------

def _show(P, what: str, status) -> None:
    print(what)
    if isinstance(status, dict):
        for line in P.summary(status):
            print("  " + line)


def run(args, run_of=None) -> int:
    """`th pod <sub>` (cli.cmd_pod). `run_of(args)` gives the run for `stop --save`."""
    from . import pod as P
    from .ftcli import format_value, get_field
    sub = args.sub
    if sub in ("start", "stop"):
        from .jobguard import refuse_inside_job_agent
        refuse_inside_job_agent(f"pod {sub}", "the job started the pod outside this sandbox, where nothing started here "
                                "can serve it; `pod new` replaces the pod, and `pod fault|ignore|hangup|fail-connects` "
                                "change what it does")
    if sub == "start":
        state = P.start(mode=args.mode, fresh=not args.keep, ref=args.ref, library=not args.no_library)
        print(json.dumps(state, indent=2))
        _show(P, f"pod started ({P.MODES[state['mode']]})", P.status())
        if not state.get("dylib"):
            print("started without ImpossiBLE's library: `th launch` will not inject it")
        return 0
    if sub == "stop":
        save = run_of(args).path if args.save and run_of else None
        print("stopped" if P.stop(save_to=save) else "not running")
        return 0
    if sub == "library":
        print(P.impossible_dylib())
        return 0
    if sub == "o5data":
        text = P.o5_data(args.ref)
        if args.out:
            from pathlib import Path
            Path(args.out).write_text(text)
            print(args.out)
        else:
            print(text)
        return 0
    if sub == "log":
        lines = filter_log(P.log_lines(), grep=args.grep, last=args.last, supervisor=args.supervisor)
        print(len(lines) if args.count else ("\n".join(lines) or "(no matching lines)"))
        return 0
    if sub == "new":
        state = P.new_pod(args.mode)
        _show(P, f"a new {P.MODES[state['mode']]} pod, not paired; the app still holds the pod it had until it is "
                 "deactivated or discarded there", P.status())
        return 0
    if sub == "status":
        state = P.current()
        snapshot = P.status()
        if args.field:
            print(format_value(get_field(snapshot, args.field)))
        elif args.json:
            print(json.dumps(snapshot, indent=2))
        else:
            pods, again = P.restarts()
            print(f"pod {(state or {}).get('sha') or (state or {}).get('source') or ''}: API {(state or {}).get('api')}, "
                  f"socket {(state or {}).get('socket')}, log {(state or {}).get('log')}"
                  + (f"; pod {pods} since it started" if pods > 1 else "")
                  + (f"; restarted after an error {again} time(s)" if again else ""))
            for line in P.summary(snapshot):
                print(line)
        return 0
    if sub == "api":
        try:
            body = json.loads(args.body) if args.body else None
        except ValueError as e:
            raise HarnessError(f"pod api: the body is not JSON ({e}); quote it: "
                               "'{\"command\": \"changeReservoir\", \"value\": 45}'") from None
        result = P.api(args.method.upper(), args.path, body)
        print(format_value(get_field(result, args.field)) if args.field else json.dumps(result, indent=2))
        return 0
    if sub == "command":
        body = command_body(args.name, args.value, **parse_extra(args.extra))
        _show(P, f"sent {json.dumps(body)}", P.api("POST", "/command", body))
        return 0
    body, what = typed_command(args)
    _show(P, what, P.api("POST", "/command", body))
    return 0


def add_parsers(sp) -> None:
    """`pod` and its subcommands, onto th's subparsers. Returns nothing; cli.build_parser sets the handler."""
    from .pod import ALERT_SLOTS, FAULTS, MODES
    st = sp.add_parser("start", help="start one for this checkout (stopping any running one); `th launch` then injects "
                                     "ImpossiBLE into the app")
    st.add_argument("--mode", choices=sorted(MODES), default="dash", help="dash (default) or o5 (Omnipod 5)")
    st.add_argument("--keep", action="store_true", help="bring back the earlier pod from its state file (still paired) "
                                                        "instead of a new one")
    st.add_argument("--ref", help="pod branch or tag to build (default $TH_POD_REF, else main)")
    st.add_argument("--no-library", action="store_true",
                    help="start the pod without building ImpossiBLE's library: for an app that gets it another way "
                         "(launched from Xcode with DYLD_INSERT_LIBRARIES in its scheme)")
    so = sp.add_parser("stop", help="stop it; launches no longer inject ImpossiBLE")
    so.add_argument("--save", action="store_true", help="first keep its status and log in the run"); so.add_argument("--run")
    nw = sp.add_parser("new", help="replace the pod with a new, unpaired one (the app is not told: as a pod thrown "
                                   "away without deactivating it). After a Deactivate in the app a new pod comes by itself")
    nw.add_argument("--mode", choices=sorted(MODES), help="the new pod's type (default: the same)")
    ss = sp.add_parser("status", help="what the pod holds: pairing, progress, reservoir, delivery, alerts, fault")
    ss.add_argument("--json", action="store_true", help="the pod's whole /status")
    ss.add_argument("--field", metavar="A.B", help="one field of /status (paired, connected, progress, reservoir, "
                                                   "delivered, fault, alerts, bolusActive, ...); prints just the value")
    lg = sp.add_parser("log", help="the pod's own log: the controller's HELLO, pairing rounds, each command")
    lg.add_argument("--last", type=int, metavar="N"); lg.add_argument("--grep", metavar="REGEX", help="case-insensitive")
    lg.add_argument("--count", action="store_true", help="print only how many lines match")
    lg.add_argument("--supervisor", action="store_true", help="only the harness's lines: each start, restart and new pod")
    ap = sp.add_parser("api", help="any request to the pod's API: GET /status, POST /command '{\"command\": ...}'")
    ap.add_argument("method", choices=["GET", "POST", "get", "post"]); ap.add_argument("path"); ap.add_argument("body", nargs="?")
    ap.add_argument("--field", metavar="A.B", help="print one field of the answer")
    cm = sp.add_parser("command", help="POST /command by name: " + ", ".join(COMMANDS))
    cm.add_argument("name", choices=COMMANDS); cm.add_argument("--value", type=float)
    cm.add_argument("extra", nargs="*", metavar="KEY=VALUE", help="other fields, e.g. beforeProcessing=true")
    rs = sp.add_parser("reservoir", help="set what is left in the pod, in units (below the app's low reservoir setting "
                                         "to see its alert; 0 for an empty pod)")
    rs.add_argument("units", type=float)
    ag = sp.add_parser("age", help="set how long the pod has been active: 71h30m, 79h, 3d (expires at 72 h; at 80 h it "
                                   "faults with 0x1C at the next command)")
    ag.add_argument("age", metavar="DURATION")
    al = sp.add_parser("alerts", help="raise the pod's alert slots (" + ", ".join(ALERT_SLOTS) + "), or `clear`")
    al.add_argument("slots", nargs="*", metavar="SLOT"); al.add_argument("--mask", type=lambda v: int(v, 0), help="the slot mask itself")
    fl = sp.add_parser("fault", help="fault the pod (delivery stops; it must be replaced): a code (0x14) or "
                                     + ", ".join(FAULTS) + "; `clear` clears it")
    fl.add_argument("code", metavar="CODE|NAME|clear")
    cr = sp.add_parser("crash", help="crash the pod at the app's next command, before it is processed (not applied) or "
                                     "after (applied, the answer lost): an unacknowledged command. The pod comes back "
                                     "with its state")
    cr.add_argument("when", choices=["before", "after"])
    ig = sp.add_parser("ignore", help="leave the next N messages unanswered with the link up, as a pod that did not hear them")
    ig.add_argument("count", type=int)
    hu = sp.add_parser("hangup", help="hang up on each of the next N messages without answering, as a pod that drops "
                                      "the link during a command")
    hu.add_argument("count", type=int)
    hu.add_argument("--after-answering", action="store_true", help="hang up once the app has acknowledged the answer instead")
    fc = sp.add_parser("fail-connects", help="make the next N connects fail: service discovery unanswered, then a hang-up")
    fc.add_argument("count", type=int)
    fc.add_argument("--hang-up-after", type=float, metavar="S", help="seconds until the hang-up (the pod's default: 7)")
    sp.add_parser("library", help="build ImpossiBLE's simulator library if needed and print its path")
    od = sp.add_parser("o5data", help="the Omnipod 5 registration data a --pump pod-o5 build compiles into OmnipodKit "
                                      "(O5Data.swift)")
    od.add_argument("--out", metavar="PATH"); od.add_argument("--ref", help="pod branch or tag (default $TH_POD_REF, else main)")
