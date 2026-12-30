"""`th nightscout`: the Nightscout an app under test uploads to (harness/nightscout.py has the processes, nsproxy.py the
request log and the failures, flows/nightscout.py Trio's screens)."""
from __future__ import annotations

import datetime as dt
import json
import re

from .util import HarnessError

LISTS = ("entries", "treatments", "devicestatus")


def _local(value) -> str:
    """A Nightscout time (epoch milliseconds or ISO 8601) as local time."""
    try:
        t = dt.datetime.fromtimestamp(value / 1000) if isinstance(value, (int, float)) else \
            dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except (ValueError, OverflowError, OSError):
        return str(value)
    return t.strftime("%m-%d %H:%M:%S")


def _pairs(d: dict, keys: tuple[str, ...]) -> str:
    return "  ".join(f"{k}={d[k]}" for k in keys if d.get(k) not in (None, "", 0) or d.get(k) == 0 and k in ("insulin", "carbs"))


def _reach(d: dict, *path):
    for k in path:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def line(kind: str, d: dict) -> str:
    """One stored document on one line."""
    if kind == "entries":
        return f"{_local(d.get('date') or d.get('dateString'))}  {d.get('sgv', d.get('mbg', '?')):>4} mg/dL  " \
               + _pairs(d, ("direction", "type", "device"))
    if kind == "treatments":
        return f"{_local(d.get('created_at'))}  {d.get('eventType') or '?':<20} " + _pairs(
            d, ("insulin", "carbs", "fat", "protein", "absolute", "rate", "duration", "glucose", "notes", "enteredBy"))
    oa = d.get("openaps") or {}
    say = {"iob": _reach(oa, "iob", "iob"), "cob": _reach(oa, "suggested", "COB"), "bg": _reach(oa, "suggested", "bg"),
           "reservoir": _reach(d, "pump", "reservoir"), "pump": _reach(d, "pump", "status", "status")}
    return f"{_local(d.get('created_at'))}  {d.get('device') or '?':<10} " + _pairs(say, tuple(say))


def request_line(r: dict) -> str:
    when = r["time"][11:23]
    if "event" in r:
        return f"{when}  -- {r['event']}: {r['note']}"
    if not r["path"]:
        return f"{when}  (connection)  {r['fault']}"
    status = f"{r['status']}" + (f" ({r['fault']})" if r.get("fault") else "") + (f" ({r['error']})" if r.get("error") else "")
    size = f"  {r['items']} item(s)" if "items" in r else f"  {r['bytes']} bytes" if r.get("bytes") else ""
    return f"{when}  {r['method']:<6} {r['path']}  -> {status}  {r['ms']} ms{size}"


def fault_body(args) -> dict | None:
    """What `fail`'s options ask of the proxy (nsproxy.make_fault); None to only show the fault in force."""
    kinds = [k for k, given in (("status", args.status is not None), ("refuse", args.refuse),
                                ("delay", args.delay is not None)) if given]
    scope = {"seconds": args.seconds, "count": args.count, "path": args.path, "method": args.method}
    scope = {k: v for k, v in scope.items() if v is not None}
    if args.clear:
        if kinds or scope:
            raise HarnessError("nightscout fail: --clear goes alone")
        return {"clear": True}
    if len(kinds) > 1:
        raise HarnessError("nightscout fail: one of --status, --refuse and --delay")
    if not kinds:
        if scope:
            raise HarnessError("nightscout fail: say how: --status 503, --refuse or --delay 20")
        return None
    body = {"kind": kinds[0], **scope}
    if kinds[0] != "refuse":
        body[kinds[0]] = getattr(args, kinds[0])
    from .nsproxy import make_fault
    try:
        make_fault(**body)
    except ValueError as e:
        raise HarnessError(f"nightscout fail: {e}") from None
    return body


def _bundle_id() -> str:
    from .build import BuildInfo
    from .config import CONFIG
    bi = BuildInfo.load()
    return bi.bundle_id if bi else CONFIG.bundle_id("sim")


def _simulator(driver, target: str, sub: str):
    from . import apps
    if target != "sim":
        raise HarnessError(f"nightscout {sub}: the simulator only (--target sim): the certificate is trusted there and "
                           "nowhere else, and Nightscout listens on this Mac's loopback")
    if apps.current().key != "trio":
        raise HarnessError(f"nightscout {sub}: Trio only; the harness has no flow for {apps.current().name}'s Nightscout service")
    return driver("sim")


def run(args, run_of=None, driver=None, target: str = "sim") -> int:
    """`th nightscout <sub>` (cli.cmd_nightscout). `run_of(args)` gives the run, `driver(target)` the device."""
    from . import nightscout as N
    from . import nsproxy
    from .ftcli import format_value, get_field
    sub = args.sub
    if sub in ("start", "stop"):
        from .jobguard import refuse_inside_job_agent
        refuse_inside_job_agent(f"nightscout {sub}", "the job started Nightscout outside this sandbox, where nothing "
                                "started here can serve it; `nightscout fail` makes uploads fail")
    if sub == "start":
        N.start()
        print("\n".join(N.summary()))
        print("next: `th nightscout connect` (Trio on the simulator)")
        return 0
    if sub == "stop":
        save = run_of(args).path if args.save and run_of else None
        print("stopped" if N.stop(save_to=save) else "not running")
        return 0
    if sub == "status":
        s = N.status()
        print(format_value(get_field(s, args.field)) if args.field else json.dumps(s, indent=2) if args.json
              else "\n".join(N.summary(s)))
        return 0
    if sub in LISTS:
        docs = N.collection(sub, args.last or (100000 if args.count else 20))
        if args.json:
            print(json.dumps(docs, indent=2))
        elif args.count:
            print(len(docs))
        else:
            print("\n".join(line(sub, d) for d in docs) or f"(Nightscout holds no {sub})")
        return 0
    if sub == "profile":
        docs = N.collection("profile", 1)
        if not docs:
            print("(Nightscout holds no profile)")
            return 1
        print(format_value(get_field(docs[0], args.field)) if args.field else json.dumps(docs[0], indent=2))
        return 0
    if sub == "requests":
        if not N.current():
            raise N._not_running()
        import time
        rows = nsproxy.filter_rows(N.requests(), method=args.method, path=args.path, status=args.status,
                                   since=time.time() - args.since if args.since else None, everything=args.all,
                                   last=None if args.count else args.last)
        if args.count:
            print(sum("event" not in r for r in rows))
        elif args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(request_line(r))
                if args.bodies and r.get("body") is not None:
                    print("    " + json.dumps(r["body"]))
            if not rows:
                print("(no matching requests)")
        return 0
    if sub == "fail":
        body = fault_body(args)
        answer = N.control(body)
        if args.clear:
            print("cleared" if answer.get("was") else "no failure was set")
        else:
            print(f"{'now' if body else 'in force'}: {nsproxy.describe_fault(answer['fault'])}")
        return 0
    if sub == "log":
        lines = N.log_lines()
        if args.grep:
            rx = re.compile(args.grep, re.I)
            lines = [l for l in lines if rx.search(l)]
        print("\n".join(lines[-args.last:]) or "(no matching lines)")
        return 0
    drv = _simulator(driver, target, sub)
    from .flows import nightscout as flow
    if sub == "connect":
        r = run_of(args)
        profile = flow.connect(drv, r)
        if (r.meta or {}).get("nightscout"):
            r.update_meta(nightscout={**r.meta["nightscout"], "connected": True})
        print("Trio is connected and uploading" + (f"; its profile arrived at {profile['time'][11:19]}" if profile else ""))
        return 0
    if sub == "open":
        flow.open_page(drv, run_of(args), _bundle_id(), stay=args.stay)
        print("Nightscout's page is in the run as the step nightscout-page"
              + ("; Safari is still in front (`th launch --resume` goes back to the app)" if args.stay else ""))
        return 0
    raise HarnessError(f"unknown nightscout command {sub}")


def add_parsers(sp) -> None:
    """`nightscout` and its subcommands, onto th's subparsers; cli.build_parser sets the handler."""
    from .nsproxy import DEFAULT_FAULT_PATH
    sp.add_parser("start", help="start one for this checkout with an empty database (stopping any running one). The first "
                                "start builds it: about a minute, and Node.js 20 or newer")
    so = sp.add_parser("stop", help="stop it and delete its database")
    so.add_argument("--save", action="store_true", help="first keep what it holds and its request log in the run")
    so.add_argument("--run")
    ss = sp.add_parser("status", help="its address, how much it holds, the app's requests, the failure in force")
    ss.add_argument("--json", action="store_true"); ss.add_argument("--field", metavar="A.B", help="e.g. holds.entries")
    for name, what in (("entries", "glucose readings"), ("treatments", "boluses, carbs, temp basals, notes"),
                       ("devicestatus", "what the app reported of its loop and pump")):
        c = sp.add_parser(name, help=f"what Nightscout holds: {what}, newest first")
        c.add_argument("--last", type=int, metavar="N", help="how many (default 20; with --count all)")
        c.add_argument("--json", action="store_true", help="the documents whole")
        c.add_argument("--count", action="store_true", help="print only how many there are")
    pf = sp.add_parser("profile", help="the newest profile the app uploaded, as JSON (push token and team ID hidden)")
    pf.add_argument("--field", metavar="A.B", help="e.g. store.default.basal")
    rq = sp.add_parser("requests", help="every request the API got, with its status: a reading uploaded twice is two "
                                        "requests here and one entry in Nightscout")
    rq.add_argument("--last", type=int, default=40, metavar="N", help="how many (default 40)")
    rq.add_argument("--method", metavar="POST"); rq.add_argument("--path", metavar="TEXT", help="part of the path, e.g. entries")
    rq.add_argument("--status", metavar="S", help="200, 5xx, ok or failed")
    rq.add_argument("--since", type=float, metavar="SECONDS", help="only the last SECONDS")
    rq.add_argument("--bodies", action="store_true", help="also what was sent"); rq.add_argument("--json", action="store_true")
    rq.add_argument("--count", action="store_true", help="print only how many match")
    rq.add_argument("--all", action="store_true", help="also the web page's own files")
    fl = sp.add_parser("fail", help="make requests fail: an HTTP status, a refused connection or a delay, until cleared, for "
                                    "a time or for a number of requests; alone, show the failure in force")
    fl.add_argument("--status", type=int, metavar="CODE", help="answer with this status (400-599); Nightscout never sees the request")
    fl.add_argument("--refuse", action="store_true", help="refuse connections, as a server that is down (with --count: "
                                                          "accept and reset that many)")
    fl.add_argument("--delay", type=float, metavar="SECONDS", help="hold each request this long, then pass it on (Trio "
                                                                   "gives up after 60)")
    fl.add_argument("--for", dest="seconds", type=float, metavar="SECONDS")
    fl.add_argument("--count", type=int, metavar="N", help="for the next N requests it applies to")
    fl.add_argument("--path", metavar="TEXT", help=f"only paths containing TEXT, e.g. entries (default {DEFAULT_FAULT_PATH}; '' for all)")
    fl.add_argument("--method", metavar="POST")
    fl.add_argument("--clear", action="store_true", help="end the failure")
    cn = sp.add_parser("connect", help="connect Trio to it through Settings > Services > Nightscout and turn uploading on")
    cn.add_argument("--run")
    op = sp.add_parser("open", help="screenshot Nightscout's page in the simulator's Safari, then go back to the app")
    op.add_argument("--stay", action="store_true", help="leave Safari in front"); op.add_argument("--run")
    lg = sp.add_parser("log", help="Nightscout's own log")
    lg.add_argument("--last", type=int, default=60, metavar="N"); lg.add_argument("--grep", metavar="REGEX", help="case-insensitive")
