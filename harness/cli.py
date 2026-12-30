"""`th` command line: one entry point for everything the Claude skills call. `--app loop` (or TH_APP=loop) points every
command at Loop instead of Trio (harness/apps.py)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

from .config import CONFIG, ENV_FILE, REPO_ROOT
from .util import tmp_path, HarnessError, log, run, which, port_open


TARGET_ALIASES = {"sim": "sim", "simulator": "sim",
                  "device": "rooted-vnc", "rooted-vnc": "rooted-vnc", "vnc": "rooted-vnc", "phone": "rooted-vnc",
                  "iphone-usb": "iphone-usb", "mirror": "iphone-usb", "mirroring": "iphone-usb",
                  "watch": "watch", "watch-sim": "watch"}
TARGETS = ("sim", "rooted-vnc", "iphone-usb", "watch")


def norm_target(t: str | None) -> str:
    t = (t or os.environ.get("TH_TARGET") or "sim").lower()
    if t not in TARGET_ALIASES:
        raise HarnessError(f"unknown target {t!r} (sim | rooted-vnc | iphone-usb | watch)")
    return TARGET_ALIASES[t]


def get_driver(target: str, *, local: bool = False):
    """Local driver, or a proxy to `th daemon` when one is running for this target.

    sim        — iOS Simulator (simctl + WebDriverAgent)
    rooted-vnc — jailbroken iPhone over TrollVNC (+ SSH), screenshots/taps at native resolution
    iphone-usb — any iPhone through macOS iPhone Mirroring (phone-harness), no root
    watch      — the Watch app on a watchOS simulator paired with the sim (harness/watch.py)
    """
    target = norm_target(target)
    if not local and not os.environ.get("TH_NO_DAEMON"):
        from . import daemon as D
        if D.is_running(target):
            return D.RemoteDriver(target)
    if target == "sim":
        from .sim import SimulatorDriver
        return SimulatorDriver()
    if target == "watch":
        from .watch import WatchDriver
        return WatchDriver()
    if target == "rooted-vnc":
        from .vnc import VNCDriver
        return VNCDriver()
    from .mirror import MirrorDriver
    return MirrorDriver()


def _target(args) -> str:
    return norm_target(getattr(args, "target", None))


def _run(args):
    from .report import Run
    return Run.current(getattr(args, "run", None))


def _app():
    from . import apps
    return apps.current()


# ---------------- doctor -----------------

def cmd_doctor(args):
    """Environment check, per connection mode. `th doctor` = general + all modes; `th --target X doctor` = that mode only."""
    from . import xcode
    ok = True
    want = norm_target(getattr(args, "target", None)) if getattr(args, "target", None) else None

    def item(name, good, detail="", *, warn=False):
        nonlocal ok
        if not good and not warn:
            ok = False
        tag = "ok" if good else ("warn" if warn else "MISSING")
        print(f"  [{tag}] {name}{': ' + detail if detail else ''}")

    print("General")
    app = xcode.find_xcode()
    item("Xcode.app", app, f"{app} (v{xcode.xcode_version(app)})" if app else "run ./bootstrap-xcode.sh")
    for t in ("gh", "git", "tesseract"):
        item(t, which(t), which(t) or "")
    cp = run(["gh", "auth", "status"], check=False, quiet=True); item("gh auth", cp.returncode == 0)
    from . import build as B
    try:
        proto = B.git_protocol()
        # TandemKit is a submodule of the apps under test, so listing it checks that GitHub is reachable
        # through the configured transport (over SSH that needs a working key even for a public repo)
        url = "https://github.com/jwoglom/TandemKit.git"
        cp = run(["git", "ls-remote", url, "HEAD"], check=False, quiet=True, env=B.git_env(), timeout=30)
        hint = {"ssh": "no usable SSH key: ssh-add it, or TH_GIT_PROTOCOL=https",
                "https": "cannot reach github.com over HTTPS: check the network (private repos also need gh auth login)",
                "token": "TH_GIT_TOKEN cannot reach it"}[proto]
        item(f"GitHub git access ({proto})", cp.returncode == 0, "TandemKit reachable" if cp.returncode == 0 else hint)
    except HarnessError as e:
        item("GitHub git access", False, str(e))
    try:
        import pymobiledevice3, requests, PIL  # noqa: F401
        item("python deps", True)
    except ImportError as e:
        item("python deps", False, str(e))
    a = _app()
    item(f"{a.repo_key} checkout ({a.name})", True, str(a.checkout)
         + ("" if (a.checkout / a.workspace).exists() else " (cloned on first build)"))
    item("harness.env", ENV_FILE.exists(), str(ENV_FILE) if ENV_FILE.exists() else "cp harness.env.example harness.env")
    free = shutil.disk_usage("/").free // 2**30
    item("disk free", free >= 12, f"{free} GB (a {a.name} build needs ~10 GB of derived data)", warn=free >= 8)
    from . import daemon as DM

    if want in (None, "sim"):
        print("simulator")
        if app:
            try:
                rts = xcode.list_runtimes(); item("iOS runtime", rts, ", ".join(r["name"] for r in rts) or "th sim install-runtime")
                wrts = xcode.list_runtimes("watchOS"); item(f"watchOS runtime ({a.name} embeds a Watch app)", wrts,
                                                            ", ".join(r["name"] for r in wrts) or "th sim install-runtime --platform watchOS")
                devs = [d for d in xcode.list_devices() if d["name"] == CONFIG.get("TH_SIM_NAME")]
                item(f"simulator '{CONFIG.get('TH_SIM_NAME')}' ({CONFIG.get('TH_SIM_DEVICE')})", devs,
                     f"{devs[0]['state']} {devs[0]['runtimeIdentifier'].split('.')[-1]}" if devs else "created by th sim boot", warn=not devs)
            except HarnessError as e:
                item("simctl", False, str(e)[:160])
        from . import wda as W
        xr = W.xctestrun(); item("WebDriverAgent built", xr, xr.name if xr else "th wda build")
        item("WebDriverAgent running", W.is_running(), "port 8100" if W.is_running() else "th wda start (after th sim boot)", warn=True)
        item("sim daemon", DM.is_running("sim"), "" if DM.is_running("sim") else "th --target sim daemon start", warn=True)
        item("idb (optional fallback)", which("idb_companion"), which("idb_companion") or "not needed with WDA", warn=True)

    if want in (None, "sim", "watch"):
        print("watch (paired with the simulator; --watch / --target watch)")
        from . import watch as WT
        try:
            cur = WT.current_pair()
            item("phone + watch pair in use", cur, f"{WT.model_name(cur[0])}" if cur else
                 "none yet: th watch pair (each watch model gets its own phone simulator)", warn=True)
        except HarnessError as e:
            item("simctl pairs", False, str(e)[:160], warn=True)
        xr = WT.xctestrun(); item("watch agent built", xr, xr.name if xr else "th watch agent build (or start)", warn=True)
        item("watch agent running", WT.is_running(), "" if WT.is_running() else "th watch agent start", warn=True)

    if want in (None, "rooted-vnc"):
        print("rooted-vnc (jailbroken iPhone)")
        from . import devices as D
        try:
            devs = D.usbmux_devices()
            item("usbmuxd device", devs, "; ".join(f"{d.get('name','?')} iOS {d.get('ios','?')} ({d['connection']})" for d in devs) or "plug in + trust")
        except HarnessError as e:
            item("usbmuxd", False, str(e)[:120])
        item("TH_DEVICE_UDID", CONFIG.get("TH_DEVICE_UDID"), "set" if CONFIG.get("TH_DEVICE_UDID") else "blank = only connected device", warn=True)
        item("iproxy", which("iproxy"), which("iproxy") or "brew install libusbmuxd")
        item("TH_VNC_PASSWORD", CONFIG.get("TH_VNC_PASSWORD"), "set" if CONFIG.get("TH_VNC_PASSWORD") else "TrollVNC full-access password, in .env")
        item("TH_DEVICE_PASSCODE", CONFIG.get("TH_DEVICE_PASSCODE"), "set" if CONFIG.get("TH_DEVICE_PASSCODE") else "needed for th device unlock, in .env")
        try:
            from .vnc import VNCDriver
            v = VNCDriver(); w, h = v.screen_size(); v.close()
            item("TrollVNC connect + auth", True, f"{w}x{h} via {'USB iproxy' if v.via_usb else v.host}")
        except Exception as e:  # noqa: BLE001
            item("TrollVNC connect + auth", False, str(e).splitlines()[0][:140])
        ssh = D.ssh_ok(); item("SSH (mobile@phone, key auth)", ssh, " ".join(D.ssh_target()[1:2]) if ssh else "ssh mobile@<phone> must work without a password")
        if ssh:
            cp = D.ssh_run("ls /var/jb/Library/MobileSubstrate/DynamicLibraries/ 2>/dev/null | grep -c AppSyncUnified; command -v uiopen", check=False, timeout=30)
            item("AppSync Unified on phone", cp.stdout.strip().startswith(("1", "2", "3", "4")), "installd hook present" if cp.returncode == 0 else "see docs/phone-setup.md")
            item("uiopen on phone", "uiopen" in cp.stdout, "")
        item("rooted-vnc daemon", DM.is_running("rooted-vnc"), "" if DM.is_running("rooted-vnc") else "th --target rooted-vnc daemon start", warn=True)

    if want in (None, "iphone-usb"):
        print("iphone-usb (iPhone Mirroring)")
        try:
            from .mirror import MirrorDriver
            st = MirrorDriver().status()
            item("iPhone Mirroring app running", st["app_running"], "", warn=True)
            item("mirroring window", bool(st["window"]), str(st["window"]) if st["window"] else "pair iPhone Mirroring first", warn=True)
        except HarnessError as e:
            item("phone-harness", False, str(e)[:120], warn=True)
        item("TH_DEVELOPER_TEAM / your own override's team (signed builds)", CONFIG.get("TH_DEVELOPER_TEAM") or a.user_team(a.checkout),
             "set" if CONFIG.get("TH_DEVELOPER_TEAM") else "needed only for Xcode installs (th build/install --xcode, iphone-usb)", warn=True)

    print("\nsummary:", "ready" if ok else "some required items missing (see MISSING above)")
    return 0 if ok else 1


# ---------------- build / install / launch -----------------

def cmd_build(args):
    from . import build as B
    src, info = B.prepare_source(branch=args.branch, pr=args.pr, repo=args.repo,
                                 in_place=Path(args.in_place) if args.in_place else None,
                                 submodules=args.submodule, fetch=not args.no_fetch, trio_branch=args.trio_branch,
                                 cherry_picks=args.cherry_pick, submodule_cherry_picks=args.submodule_cherry_pick)
    if args.checkout_only:
        print(json.dumps(info, indent=2)); return 0
    target = _target(args)
    if args.xcode and args.trollstore:
        raise HarnessError("--xcode (team-signed) and --trollstore (fake-signed) are different builds; pick one")
    # build() knows sim | device; rooted-vnc / iphone-usb are device builds (the pipeline does the same mapping, and
    # without it the --trollstore fake-sign + .ipa step was silently skipped for `th --target rooted-vnc build`).
    # --xcode is always a team-signed device build, whatever the target.
    build_target = "sim" if target == "sim" and not args.xcode else "device"
    if args.o5_data:
        from . import pod as P
        P.check_source(src, _app().name)
    bi = B.build(src, build_target, configuration=args.configuration, clean=args.clean, git_info=info,
                 trollstore=not args.xcode and (args.trollstore or target == "rooted-vnc"), o5_data=args.o5_data)
    print(json.dumps(bi.__dict__, indent=2))
    return 0


def cmd_install(args):
    from .build import BuildInfo
    bi = BuildInfo.load()
    app = Path(args.app_path) if args.app_path else (Path(bi.app_path) if bi else None)
    if not app or not app.exists():
        raise HarnessError("no built app; run `th build` first or pass --app-path")
    target = _target(args)
    from . import devices as D
    if args.xcode:
        if bi and not args.app_path and bi.target != "device":
            raise HarnessError(f"the last build is a {bi.target} build; Xcode installs need a team-signed device "
                               "build: `th build --xcode`")
        dev = D.xcode_install(app, args.device or (CONFIG.get("TH_DEVICE_UDID") if target == "rooted-vnc" else None))
        log(f"installed {app.name} on {dev} via Xcode (devicectl)")
        return 0
    if target == "sim":
        drv = get_driver("sim"); drv.boot()
        if args.reinstall and bi:
            drv.uninstall(bi.bundle_id)
        drv.install(app)
        log(f"installed {app.name} on simulator {drv.udid}")
        return 0
    if target == "watch":
        drv = get_driver("watch"); drv.boot()
        if args.reinstall and bi:
            drv.uninstall(bi.bundle_id)
        drv.install(app)
        log(f"installed {app.name}'s Watch app on watch simulator {drv.udid}")
        return 0
    # physical phones
    if target == "iphone-usb" and not (args.appsync or args.trollstore):
        dev = D.xcode_install(app, args.device)      # needs a signed build (TH_DEVELOPER_TEAM) and Developer Mode
        log(f"installed on device {dev} via Xcode (devicectl)")
        return 0
    if args.appsync:
        ipa = Path(args.ipa) if args.ipa else (Path(bi.ipa_path) if bi and bi.ipa_path else None)
        if not ipa or not ipa.exists():
            from .build import package_ipa
            ipa = package_ipa(app, CONFIG.build_dir / f"{_app().name}.ipa")
        D.appsync_install(ipa, CONFIG.get("TH_DEVICE_UDID") or None)
        log(f"installed {ipa.name} via installd (AppSync Unified)")
        return 0
    if args.trollstore or (bi and bi.target == "device-trollstore"):
        ipa = Path(args.ipa) if args.ipa else (Path(bi.ipa_path) if bi and bi.ipa_path else None)
        if not ipa or not ipa.exists():
            from .build import package_ipa
            ipa = package_ipa(app, CONFIG.build_dir / f"{_app().name}.ipa")
        url, httpd = D.trollstore_install_url(ipa)
        print(f"\nTrollStore install link (open on the phone):\n  {url}\n")
        if args.open_on_device:
            drv = get_driver("rooted-vnc")
            drv.wake()
            log("opening the link in Safari on the phone via VNC")
            drv.open_app_via_spotlight("Safari")
            time.sleep(1.5)
            w, h = drv.screen_size()
            drv.tap(w // 2, int(h * 0.93))          # focus the Safari address bar (bottom bar layout)
            time.sleep(0.8)
            drv.type_text(url + "\n")
            print("Now confirm 'Open in TrollStore' and 'Install' on the phone (th shot / th tap-text).")
        print(f"serving {ipa} for {args.serve_seconds}s ... (Ctrl-C to stop)")
        try:
            time.sleep(args.serve_seconds)
        except KeyboardInterrupt:
            pass
        httpd.shutdown()
        return 0
    dev = D.xcode_install(app, args.device or CONFIG.get("TH_DEVICE_UDID") or None)
    log(f"installed on device {dev} via Xcode (devicectl)")
    return 0


def cmd_launch(args):
    from .build import BuildInfo
    bi = BuildInfo.load()
    bundle = args.bundle_id or (bi.bundle_id if bi else CONFIG.bundle_id(_target(args)))
    target = _target(args)
    F = _app().flows
    app_name = args.app_name or _app().name
    if target == "sim":
        drv = get_driver("sim"); drv.boot()
        if args.preseed_onboarding:
            if not drv.is_installed(bundle):
                raise HarnessError(f"{bundle} not installed on the simulator; run `th install` first")
            paths = F.preseed_simulator(drv, bundle)
            from . import nightscout as NS
            if NS.record() and _app().key == "trio":
                paths += F.preseed_therapy_settings(drv, bundle)
            log(f"pre-seeded onboarding: {[str(p) for p in paths]}")
        drv.launch(bundle, terminate_first=not args.resume)
        return 0
    if target == "watch":
        drv = get_driver("watch"); drv.boot()
        drv.launch(bundle, terminate_first=not args.resume)
        if not args.resume:
            log("Watch app launched; launch the phone app after it (`th launch`), or its WCSession may not see the watch")
        return 0
    from . import devices as D
    if target == "iphone-usb":
        drv = get_driver("iphone-usb"); drv.boot()
        drv.open_app_via_spotlight(app_name)
        return 0
    if args.preseed_onboarding and D.ssh_ok():
        if F.preseed_phone(bundle):
            log("pre-seeded onboarding/diagnostics flags over SSH")
        else:
            log(f"{_app().name} cannot be pre-seeded on a phone; walk it with `th flow onboarding-walk`")
    if args.via == "devicectl":
        D.devicectl_launch(D.pick_udid(), bundle)
    elif args.via == "ssh" or (args.via == "auto" and D.ssh_ok()):
        D.ssh_launch(bundle); log(f"launched {bundle} via uiopen over SSH")
    else:
        drv = get_driver("device"); drv.wake(); drv.open_app_via_spotlight(app_name)
    return 0


def cmd_permissions(args):
    from . import permissions as PM
    if args.sub == "build":
        print(PM.shim_path())
        return 0
    if _target(args) != "sim":
        raise HarnessError("permissions: simulator only (--target sim); on a phone, allow the prompts by hand")
    drv = get_driver("sim")
    drv.boot()
    bundle = args.bundle_id or _bundle_for("sim")
    if args.sub == "status":
        st = PM.status(drv, bundle)
        print(json.dumps(st, indent=2) if args.json else PM.describe(st))
        return 0
    if args.sub == "clear":
        PM.clear(drv, bundle)
        print("cleared (the app keeps what iOS granted until it is uninstalled)")
        return 0
    if args.sub == "grant":
        from .report import Run
        try:
            r = Run.current(args.run)
        except HarnessError:
            r = None
        cfg_notifications = PM.parse_notifications(args.notifications)
        st = PM.grant(drv, bundle, _app().flows, r, notifications=cfg_notifications,
                      alarmkit=not args.no_alarmkit, timeout=args.timeout, relaunch=not args.no_relaunch,
                      settings=not args.no_settings, app_name=_app().name)
        cfg = PM.config(cfg_notifications, not args.no_alarmkit)
        ok = PM.granted(st, cfg)
        print(("granted: " if ok else "NOT granted: ") + PM.describe(st))
        if r is not None:
            r.log_step("permissions", ("Granted: " if ok else "NOT granted: ") + PM.describe(st),
                       drv.screenshot(r.shot_path("permissions")))
        return 0 if ok else 1
    raise HarnessError(f"permissions {args.sub}?")


def cmd_faketandem(args):
    from . import faketandem as FT, ftcli as FTC
    if args.sub in ("start", "stop"):
        from .jobguard import refuse_inside_job_agent
        # The job built and started faketandem outside the sandbox, which has no network to build it or port to serve it.
        refuse_inside_job_agent(f"faketandem {args.sub}", "the job started faketandem outside this sandbox, where "
                                "nothing started here can replace it; `faketandem api` changes what the pump does")
    if args.sub == "start":
        state = FT.start(setup=args.setup, scenario=args.scenario, ref=args.ref)
        if args.seed:
            _seed_faketandem_pump(state)
        print(json.dumps({k: v for k, v in state.items() if k != "long_term_key"}, indent=2))
        for line in FT.summary():
            print(line)
        return 0
    if args.sub == "stop":
        save = Path(_run(args).path) if args.save else None
        print("stopped" if FT.stop(save_to=save) else "not running")
        return 0
    if args.sub == "seed":
        state = FT.current()
        if not state:
            raise HarnessError("no faketandem is running; `th faketandem start --setup preseed` first")
        _seed_faketandem_pump(state)
        return 0
    state = FT.current()
    if not state:
        raise HarnessError("no faketandem is running (`th faketandem start`, or trio-test-e2e --pump faketandem)")
    if args.sub == "status":
        snapshot = FT.api("GET", "/api/state")
        if args.field:
            print(FTC.format_value(FTC.get_field(snapshot, args.field)))
            return 0
        if args.json:
            print(json.dumps(snapshot, indent=2))
            return 0
        print(f"faketandem {state.get('sha') or state.get('source')}: {state['setup']}"
              + (f", scenario {state['scenario']}" if state.get("scenario") else "")
              + f"; GATT {state['gatt']}, API {state['api']}, log {state['log']}")
        for line in FT.summary(snapshot):
            print(line)
        return 0
    if args.sub == "pairing":
        print(FT.set_pairing_state(args.state) if args.state else FT.api("GET", "/api/bluetooth/pairingstate")["pairingState"])
        return 0
    if args.sub == "history":
        types = FTC.parse_types(args.type)
        if args.all and not (types or args.last or args.since):
            print(json.dumps(FT.api("GET", f"/api/history?limit={args.limit}"), indent=2))
        elif types or args.last or args.since or args.json:
            entries = FTC.filter_history(FT.api("GET", f"/api/history?limit={args.limit}").get("entries", []),
                                         types=types, last=args.last, since=args.since)
            if args.json or args.all:
                print(json.dumps(entries, indent=2))
            elif args.count:
                print(len(entries))
            else:
                print("\n".join(map(FTC.format_entry, entries)) or "(no matching records)")
        else:
            print("\n".join(FT.history_doses(args.limit)))
        return 0
    if args.sub == "scenario":
        body = json.loads(Path(args.scenario).read_text()) if Path(args.scenario).is_file() else {"preset": args.scenario}
        result = FT.api("POST", "/api/state/scenario", body)
        print(json.dumps(result.get("scenario"), indent=2))
        return 0
    if args.sub == "api":
        try:
            body = json.loads(args.body) if args.body else None
        except ValueError as e:
            raise HarnessError(f"faketandem api: the body is not JSON ({e}); quote it: '{{\"units\": 1.5}}'") from None
        result = FTC._call(FT, args.method.upper(), args.path, body)
        print(FTC.format_value(FTC.get_field(result, args.field)) if args.field else json.dumps(result, indent=2))
        return 0
    return FTC.run(FT, args)


def cmd_pod(args):
    from . import podcli
    return podcli.run(args, run_of=_run)


def cmd_libre3(args):
    from . import libre3cli
    return libre3cli.run(args, run_of=_run)


def cmd_g7(args):
    from . import g7cli
    return g7cli.run(args, run_of=_run)


def cmd_nightscout(args):
    from . import nightscoutcli
    return nightscoutcli.run(args, run_of=_run, driver=get_driver, target=_target(args))


def _kv_pairs(items: list[str] | None, what: str) -> dict:
    """KEY=VALUE options into a dict; KEY= (empty) removes the key."""
    out = {}
    for item in items or []:
        if "=" not in item:
            raise HarnessError(f"{what}: {item!r} is not KEY=VALUE (KEY= removes the key)")
        k, v = item.split("=", 1)
        out[k.strip()] = v if v != "" else None
    return out


def versionmock_spec(args) -> dict:
    """`th versionmock set`'s options as a versionmock spec (harness/versionmock.py build_config)."""
    from . import versionmock as VM
    spec: dict = {}
    for f in ("version", "dev_version", "build_number", "branch", "sha", "latest", "latest_dev"):
        if getattr(args, f, None) is not None:
            spec[f] = getattr(args, f)
    if args.build_detail:
        spec["build_details"] = _kv_pairs(args.build_detail, "--build-detail")
    if args.info:
        spec["info"] = _kv_pairs(args.info, "--info")
    if args.blacklist and args.blacklist_entry:
        raise HarnessError("give --blacklist FILE or --blacklist-entry JSON (repeatable), not both")
    if args.blacklist:
        spec["blacklist"] = sys.stdin.read() if args.blacklist == "-" else VM.entries_from(args.blacklist)
    elif args.blacklist_entry:
        try:
            spec["blacklist"] = VM.blacklist_json([json.loads(e) for e in args.blacklist_entry])
        except ValueError as e:
            raise HarnessError(f"--blacklist-entry: not JSON: {e}") from e
    if args.blacklist_status:
        spec["blacklist_status"] = args.blacklist_status
    if args.fail:
        spec["fail"] = sorted(set(args.fail))
    routes = []
    for url, src in args.route or []:
        if src.startswith("status:"):
            routes.append({"url": url, "status": int(src.split(":", 1)[1]), "body": ""})
        elif src in ("offline", "timeout", "cannot-find-host"):
            routes.append({"url": url, "error": src})
        elif Path(src).expanduser().is_file():
            routes.append({"url": url, "status": 200, "body_text": Path(src).expanduser().read_text()})
        else:
            raise HarnessError(f"--route {url} {src}: give a file, status:N, offline, timeout or cannot-find-host")
    if routes:
        spec["routes"] = routes
    if args.reset_every_launch:
        spec["reset_every_launch"] = True
    if "latest" not in spec and spec.get("version") and not args.real_config:
        spec["latest"] = spec["version"]         # no "Update Available" unless --latest asks for one
    return spec


def _bundle_for(target: str) -> str:
    from .build import BuildInfo
    bi = BuildInfo.load()
    return bi.bundle_id if bi else CONFIG.bundle_id(target)


def _versionmock_driver(target: str):
    if target not in ("sim", "rooted-vnc"):
        raise HarnessError("versionmock: --target sim or rooted-vnc (the shim cannot be loaded into an app on a "
                           "phone without a jailbreak)")
    return get_driver(target)


def cmd_versionmock(args):
    from . import versionmock as VM
    target = _target(args)
    if args.sub == "build":
        print(VM.shim_path(target if target in VM.SDKS else "sim"))
        return 0
    if args.sub == "show":
        state = VM.current()
        if not state:
            print("no version mock set")
            return 0
        from .util import read_json
        cfg = read_json(VM.ACTIVE_DIR / "config.json", {})
        print(json.dumps({**state, "config": cfg}, indent=2) if args.json else
              f"{state['bundle_id']} on {state['target']}: {state['summary']}\nconfig: {VM.ACTIVE_DIR / 'config.json'}")
        return 0
    drv = _versionmock_driver(target)
    bundle = args.bundle_id or _bundle_for(target)
    if args.sub == "set":
        spec = versionmock_spec(args)
        if target == "sim":
            drv.boot()
        state = VM.activate(spec, target=target, bundle_id=bundle, drv=drv)
        print(f"version mock set for {bundle} on {target}: {state['summary']}")
        if args.relaunch:
            VM.relaunch(drv, target, bundle, _app().name)
            print("relaunched")
        else:
            print("takes effect at the next launch (`th launch`, or `th versionmock set ... --relaunch`)")
        return 0
    if args.sub == "clear":
        state = VM.deactivate(target=target, drv=drv, remove_shim=args.remove_shim)
        print("cleared" + (f" ({state['summary']})" if state else " (none was set)")
              + "; the running app keeps it until it is relaunched")
        return 0
    if args.sub == "reset":
        VM.new_token()
        VM.resync(target=target, drv=drv)
        print("the next launch removes the version checker's cached answer and alert stamps again")
        if args.relaunch:
            VM.relaunch(drv, target, bundle, _app().name)
        return 0
    if args.sub == "log":
        evs = VM.events(drv, target, bundle)
        if args.json:
            print(json.dumps(evs, indent=2))
        for e in evs if not args.json else []:
            detail = e.get("status", e.get("error", "")) if e.get("event") == "request" else \
                     {k: v for k, v in e.items() if k not in ("t", "event")}
            print(f"{e.get('t', '?')}  {e.get('event', '?'):<15} {e.get('url', '')} {detail}")
        return 0
    if args.sub == "check":
        from .flows import trio as FT
        from .report import Run
        try:
            r = Run.current(args.run)
        except HarnessError:
            r = None
        shot = (r.shot_path("version-check") if r else tmp_path("versionmock-check.png"))
        alert, reqs = VM.wait_for_result(drv, target, bundle, timeout=args.timeout, shot=shot)
        expect = {}
        if args.expect or args.message is not None or args.no_message:
            expect["alert"] = args.expect or "update-required"
        if args.message is not None:
            expect["message"] = args.message
        elif args.no_message:
            expect["message"] = None
        ok, why = VM.verdict(expect, alert) if expect else (True, (alert or {}).get("kind", "none"))
        out = {"alert": alert, "requests": [{k: e.get(k) for k in ("url", "status", "error") if k in e} for e in reqs],
               "ok": ok, "verdict": why}
        if r:
            r.log_step("version-check", f"{'PASS' if ok else 'FAIL'}: {why}", shot, versionmock=out)
        print(json.dumps(out, indent=2))
        if alert and args.dismiss:
            FT.settle(drv, r, labels=["OK"])
        return 0 if ok else 1
    raise HarnessError(f"versionmock {args.sub}?")


def cmd_faceid(args):
    if _target(args) != "sim":
        raise HarnessError("faceid is for the simulator (--target sim)")
    get_driver("sim").face_id(args.action)
    print(args.action)
    return 0


def _seed_faketandem_pump(state: dict) -> None:
    """The installed app (simulator) with the pump already paired with this faketandem; `th launch` afterwards."""
    from . import faketandem as FT
    from .build import BuildInfo
    bi = BuildInfo.load()
    if not bi:
        raise HarnessError("no build to seed; `th build` first")
    drv = get_driver("sim")
    drv.terminate(bi.bundle_id)
    paths = _app().flows.preseed_virtual_pump(drv, bi.bundle_id, FT.paired_pump_manager_state(state), onboarding=False)
    log(f"seeded {[str(p) for p in paths]}; launch with `th launch`")


# ---------------- sim / device utilities -----------------

def cmd_busy(args):
    """Who is driving each target, from the device lock (harness/busy.py). Exit 1 if the asked target is busy."""
    from . import busy
    one = getattr(args, "target", None) or os.environ.get("TH_TARGET")
    targets = [norm_target(one)] if one else list(busy.TARGETS)
    held = False
    for t in targets:
        h = busy.holder(t)
        held = held or bool(h)
        print(f"{t:11} " + (f"busy: {busy.describe(h)}" if h else "idle"))
    return 1 if held and one else 0


def cmd_docs(args):
    """Search / browse the app's docs (https://triodocs.org, https://loopkit.github.io/loopdocs) as text
    (harness/triodocs.py)."""
    from . import triodocs as T
    if args.sub == "search":
        hits = T.search(" ".join(args.query), limit=args.limit)
        if not hits:
            print("no matches; try other words, or `th docs toc`")
        for h in hits:
            print(f"{h['title']}  —  {h['page']}\n  {h['url']}\n  {h['snippet']}\n")
    elif args.sub == "toc":
        for depth, title, path in T.toc():
            if args.depth and depth > args.depth:
                continue
            print(f"{'  ' * max(depth - 1, 0)}- {title}  ({path or '/'})")
    else:
        print(T.page(args.ref))
    return 0


def _docs_doc() -> str:
    from . import triodocs
    return triodocs.__doc__


def _busy_doc() -> str:
    from . import busy
    return busy.__doc__


def _applogs_doc() -> str:
    from . import applogs
    return applogs.__doc__


def cmd_logs(args):
    """The installed app's logs (harness/applogs.py)."""
    from . import applogs as A
    from .build import BuildInfo
    target = _target(args)
    bi = BuildInfo.load()
    built_for = "sim" if bi and bi.target == "sim" else "rooted-vnc" if bi and str(bi.target).startswith("device") else None
    bundle = args.bundle_id or (bi.bundle_id if bi and built_for == target else CONFIG.bundle_id(target))
    app = _app()
    logs = A.logs_for(app.key)
    wanted = [w for item in args.which for w in item.split(",") if w] or ["all"]
    for w in wanted:
        if w not in ("all", *logs):
            raise HarnessError(f"{app.name} has no {w} log; it has: {', '.join(logs)} (or all)")
    names = list(logs) if "all" in wanted else list(dict.fromkeys(wanted))
    texts = A.read_logs(target, bundle, names)
    if args.summary:
        print("\n".join(A.summary(texts)))
        return 0
    if args.save:
        dest = _run(args).path / "logs"
        for p in A.save(texts, dest):
            print(p)
        return 0
    if all(t is None for t in texts.values()):
        raise HarnessError(f"{app.name} ({bundle}) has not written " + ("any of its logs" if len(names) > 1
                                                                       else f"its {names[0]} log") + " yet")
    rows = A.query(texts, grep=args.grep, ignore_case=args.ignore_case,
                   since=A.parse_since(args.since) if args.since else None, level=args.level,
                   lines=None if args.count else args.lines or None)
    if args.count:
        print(len(rows))
        return 0
    print("\n".join(rows) if rows else "(no matching entries)")
    return 0


def _defaults_type(s: str) -> str:
    t = s.lstrip("-").lower()
    if t not in ("string", "int", "integer", "float", "bool", "boolean"):
        raise argparse.ArgumentTypeError(f"{s!r}: use string, int, float or bool")
    return "-" + {"integer": "int", "boolean": "bool"}.get(t, t)


def _level_name(s: str) -> str:
    return {"warn": "warning", "err": "error", "information": "info"}.get(s.lower(), s.lower())


def cmd_oref(args):
    """One oref cycle of Trio's, forced by hand and checked from Trio's log (harness/oref.py)."""
    from . import oref as O
    from .report import Run
    app = _app()
    if app.key != "trio":
        raise HarnessError(f"`th oref` checks Trio's oref cycle; {app.name} runs its own algorithm and logs it elsewhere")
    target = _target(args)
    bundle = _debug_bundle(args, target)
    try:
        r = Run.current(args.run)
    except HarnessError:
        r = None
    ok, report = O.run_cycle(get_driver(target), target, bundle, app.flows, r, trigger=not args.no_trigger,
                             wait_next=args.wait, timeout=args.timeout)
    print(report)
    return 0 if ok else 1


def _oref_doc():
    from . import oref
    return oref.__doc__


def _appdebug_doc():
    from . import appdebug
    return appdebug.__doc__


def _debug_bundle(args, target: str) -> str:
    """--bundle-id, else the app as installed on the simulator / the last build's for the phone."""
    from . import appdb, applogs
    if args.bundle_id:
        return args.bundle_id
    return appdb.installed_bundle(get_driver("sim"), _app()) if target == "sim" else applogs.default_bundle(target)


def cmd_oslog(args):
    """The system log of the app's process (harness/appdebug.py)."""
    import re
    from . import appdebug as A, applogs
    target, app = _target(args), _app()
    bundle = _debug_bundle(args, target)
    if args.enable_debug or args.disable_debug:
        subs = [args.subsystem] if args.subsystem else [s.format(bundle=bundle) for s in A.DEBUG_SUBSYSTEMS[app.key]]
        mode = A.call(target, "oslog_config", subs, bool(args.enable_debug))
        print(f"{', '.join(subs)}: {mode}")
        return 0
    if args.stream:
        log(f"recording {app.name}'s log for {args.stream:g} s")
        entries = A.call(target, "oslog_stream", app.name, args.stream, args.level or "debug", args.subsystem, args.all)
    else:
        start = applogs.parse_since(args.since).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        entries = A.call(target, "oslog_entries", app.name, start, args.level or "info", args.subsystem, args.all)
    if args.grep:
        rx = re.compile(args.grep, re.I if args.ignore_case else 0)
        entries = [e for e in entries if rx.search(e["msg"]) or rx.search(e["category"])]
    lines = [A.format_entry(e) for e in entries]
    if args.save:
        dest = _run(args).path / "logs" / f"oslog-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(lines) + "\n")
        print(f"{dest} ({len(lines)} entries)")
        return 0
    print("\n".join(lines[-args.lines:] if args.lines else lines) or "(no matching entries)")
    return 0


def cmd_crashes(args):
    """The app's crash reports (harness/appdebug.py)."""
    from . import appdebug as A, applogs
    target, app = _target(args), _app()
    bundle = _debug_bundle(args, target)
    run_ = None
    try:
        run_ = _run(args)
    except HarnessError:
        pass
    since = (applogs.parse_since(args.since).timestamp() if args.since
             else (A.run_started(run_) if run_ else None) or time.time() - 86400)
    if args.save:
        if not run_:
            raise HarnessError("--save needs a run (`th run new <name>` or --run DIR)")
        new = A.save_crashes(run_, target, app.name, bundle, since)
        for r in new:
            print(f"== crashes/{r['name']}\n{A.summarize_crash(r['text'], args.frames)}")
        print(f"{len(new)} new crash reports saved into {run_.path / 'crashes'}")
        return 0
    reports = A.call(target, "crash_reports", app.name, bundle, since)
    for r in reports:
        print(f"== {r['name']}\n{A.summarize_crash(r['text'], args.frames)}")
    if not reports:
        print(f"(no crash reports of {bundle} since {time.strftime('%Y-%m-%d %H:%M', time.localtime(since))})")
    return 0


def cmd_files(args):
    """Files in the app's Documents/ (harness/appdebug.py)."""
    from . import appdebug as A
    target = _target(args)
    bundle = _debug_bundle(args, target)
    if args.sub == "ls":
        files = A.call(target, "list_files", bundle, args.path or "")
        for f in files:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(f["mtime"])) if f.get("mtime") else ""
            print(f"{f['size']:>10}  {when:16}  {f['path']}")
        if not files:
            print(f"(no files under Documents/{args.path or ''})")
        return 0
    text = A.decode_file(args.path, A.call(target, "read_file", bundle, args.path))
    if args.save:
        dest = _run(args).path / "files" / args.path.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        print(dest)
        return 0
    print(text)
    return 0


def cmd_perf(args):
    """CPU and memory of the running app (harness/appdebug.py)."""
    import csv
    from . import appdebug as A
    target, app = _target(args), _app()
    bundle = _debug_bundle(args, target)
    run_ = None
    if args.save:
        run_ = _run(args)
    if args.leaks:
        log("running leaks on the app (minutes on a small Mac)")
        r = A.call(target, "leaks", bundle)
        print(r["summary"])
        if r.get("restricted"):
            print("note: the build is not debuggable (no get-task-allow), so leaks saw only read-only memory: the "
                  "count is a lower bound")
        for count, size, name in r["types"]:
            print(f"{count:>6} {size:>10} B  {name}")
        if run_:
            run_.log_step("perf", r["summary"])
        return 0
    fields = ["time", "pid", "cpu", "rss_mb", "footprint_mb", "threads", "cpu_time"]
    rows = []
    start = time.time()
    for k in range(int((args.watch or 0) // args.interval) + 1):       # samples at 0, interval, ... watch seconds
        time.sleep(max(0.0, start + k * args.interval - time.time()))
        s = A.call(target, "perf_sample", app.name, bundle)
        s["time"] = time.strftime("%H:%M:%S", time.localtime(s.pop("t")))
        rows.append(s)
        print("  ".join(f"{k}={s.get(k)}" for k in fields))
    if run_:
        out = run_.path / "perf.csv"
        new = not out.exists()
        with open(out, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerows(rows)
        fp = [r["footprint_mb"] for r in rows if r.get("footprint_mb") is not None]
        note = (f"{len(rows)} samples: cpu avg {sum(r['cpu'] for r in rows) / len(rows):.1f}% max "
                f"{max(r['cpu'] for r in rows):.1f}%" + (f", footprint {min(fp)}-{max(fp)} MB" if fp else ""))
        run_.log_step("perf", note, file="perf.csv")
        print(f"{out}: {note}")
    return 0


def _appdb_doc():
    from . import appdb
    return appdb.__doc__


def cmd_db(args):
    """The app's Core Data store on the simulator (harness/appdb.py)."""
    from . import appdb as A
    if _target(args) != "sim":
        raise HarnessError("th db works on the simulator only (--target sim)")
    drv = get_driver("sim")
    bundle = args.bundle_id or A.installed_bundle(drv, _app())
    roots = A.containers(drv, bundle)
    if args.sub == "stores":
        default = A.STORES[_app().key]
        found = A.stores(roots)
        for p in found:
            print(("* " if p.name == default else "  ") + str(p))
        if not found:
            print(f"(no SQLite files readable in {bundle}'s containers)")
        return 0
    store = A.pick_store(roots, _app().key, args.store)
    if args.sub == "tables":
        for name, n in A.tables(store):
            print(f"{name:40} {n}")
    elif args.sub == "schema":
        for name, kind in A.schema(store, args.table):
            print(f"{name:40} {kind}")
    elif args.sub == "query":
        cols, rows = A.query(store, args.sql)
        if args.json:
            print(json.dumps([dict(zip(cols, r)) for r in rows], indent=1, default=str))
        else:
            print("\t".join(cols))
            for r in rows:
                print("\t".join("NULL" if v is None else str(v) for v in r))
        print(f"({len(rows)} rows)", file=sys.stderr)
    elif args.sub == "exec":
        run_ = None
        try:
            run_ = _run(args)
        except HarnessError:
            pass
        A.wait_closed(drv, bundle, store)
        saved = A.backup(store, run_.path / "db") if run_ else None
        if saved:
            log(f"saved {store.name} as it was before this run's first change: {saved}")
        try:
            n = A.execute(store, args.sql)
            print(f"{n} rows changed in {store.name}")
            if run_:
                run_.log_step("db", f"{n} rows changed in {store.name}: {args.sql}")
        finally:                    # a failed change leaves the store as it was; bring the app back either way
            if args.relaunch:
                drv.launch(bundle)
                log(f"relaunched {bundle}")
    return 0


def cmd_sim(args):
    from . import xcode
    sub = args.sub
    if sub == "list":
        for d in xcode.list_devices():
            print(f"{d['udid']}  {d['state']:9} {d['name']}  {d['runtimeIdentifier'].split('.')[-1]}")
    elif sub == "runtimes":
        for r in xcode.list_runtimes():
            print(f"{r['identifier']}  {r['name']}")
    elif sub == "install-runtime":
        cmd = ["xcodebuild", "-downloadPlatform", args.platform]
        if args.version:
            cmd += ["-buildVersion", args.version]
        run(cmd, env=xcode.developer_env(), capture=False, timeout=7200)
    elif sub == "boot":
        drv = get_driver("sim"); drv.boot(); print(drv.udid)
    elif sub == "shutdown":
        d = xcode.ensure_simulator(); xcode.xcrun(["simctl", "shutdown", d["udid"]], check=False)
    elif sub == "erase":
        d = xcode.ensure_simulator()
        if any(p["phone"]["udid"] == d["udid"] for p in xcode.list_pairs().values()):
            raise HarnessError("this phone is paired with a watch, and an erased phone no longer links Watch apps: "
                               "`th watch pair --recreate` makes the pair anew")
        xcode.xcrun(["simctl", "shutdown", d["udid"]], check=False)
        xcode.xcrun(["simctl", "erase", d["udid"]])
    elif sub == "container":
        from .build import BuildInfo
        bi = BuildInfo.load(); drv = get_driver("sim")
        print(drv.app_data_container(args.bundle_id or bi.bundle_id))
    elif sub == "defaults":
        from .build import BuildInfo
        bi = BuildInfo.load(); drv = get_driver("sim")
        drv.defaults_write(args.bundle_id or bi.bundle_id, args.key, args.value, args.type)
    elif sub == "openurl":
        drv = get_driver("sim"); drv.open_url(args.url)
    return 0


def cmd_device(args):
    from . import devices as D
    if args.sub == "list":
        for d in D.usbmux_devices():
            print(json.dumps(d))
        from . import xcode
        if xcode.find_xcode():
            for d in D.xcode_devices():
                print("devicectl:", json.dumps(d))
    elif args.sub == "vnc-check":
        drv = get_driver("rooted-vnc")
        w, h = drv.screen_size()
        print(f"connected; framebuffer {w}x{h}")
        p = Path(args.out or str(tmp_path("vnc-check.png"))); drv.screenshot(p); print(p)
    elif args.sub == "serve-ipa":
        url, httpd = D.trollstore_install_url(Path(args.ipa))
        print(url)
        try:
            time.sleep(args.serve_seconds)
        except KeyboardInterrupt:
            pass
        httpd.shutdown()
    elif args.sub == "mirror-status":
        from .mirror import MirrorDriver
        print(json.dumps(MirrorDriver().status(), default=str))
    elif args.sub == "wake":
        get_driver("rooted-vnc").wake()
    elif args.sub == "lock":
        get_driver("rooted-vnc").power(); print("locked (power pressed); `th device unlock` to come back")
    elif args.sub == "unlock":
        ok = get_driver("rooted-vnc").unlock(); print("unlocked" if ok else "still locked"); return 0 if ok else 1
    elif args.sub == "ssh":
        cp = D.ssh_run(" ".join(args.cmd), check=False, timeout=args.timeout)
        sys.stdout.write(cp.stdout); sys.stderr.write(cp.stderr); return cp.returncode
    elif args.sub == "diag":
        print(D.diag())
    elif args.sub == "vnc-restart":
        print(D.vnc_restart())
        from . import daemon as DM
        if DM.is_running("device"):
            DM.stop("device"); time.sleep(1); DM.start("device")
            print("device daemon restarted")
    elif args.sub == "kill":
        D.ssh_kill(args.name); print("ok")
    elif args.sub == "apps":
        print(D.ssh_installed_apps())
    return 0


def cmd_daemon(args):
    from . import daemon as D
    from .jobguard import inside_job_agent, refuse_inside_job_agent
    t = _target(args)
    if inside_job_agent() and args.sub != "status":
        # The job started the daemon outside the sandbox. One started from inside it runs in the sandbox, without the
        # simulator's tools or faketandem's port, so here a restart happens inside the running daemon and nothing
        # stops it.
        running = D.is_running(t)
        if args.sub == "restart" and running:
            D.restart_in_place(t); print(f"daemon[{t}] restarted in place: a new driver, and WebDriverAgent restarted")
            return 0
        if args.sub == "start" and running:
            print(f"daemon[{t}] already running"); return 0
        refuse_inside_job_agent(
            f"daemon {args.sub}",
            "the job started the daemon outside this sandbox, where nothing started here can replace it; "
            + ("`daemon restart` restarts it in place" if running else "none is running, so report that"))
    if args.sub == "start":
        D.start(t, foreground=args.foreground); print(f"daemon[{t}] running" if not args.foreground else "")
    elif args.sub == "stop":
        D.stop(t); print(f"daemon[{t}] stopped")
    elif args.sub == "status":
        for tt in TARGETS:
            print(f"{tt}: {'running' if D.is_running(tt) else 'not running'}")
    elif args.sub == "restart":
        D.stop(t); time.sleep(0.5); D.start(t); print(f"daemon[{t}] restarted")
    return 0


def cmd_wda(args):
    from . import wda as W
    from .daemon import RemoteDriver
    drv = get_driver("sim")
    if args.sub == "build":
        print(W.build(drv.udid))
        return 0
    # The daemon owns the runner when one runs, and a sandboxed caller reaches neither its process nor its port.
    remote = isinstance(drv, RemoteDriver)
    if args.sub in ("stop", "restart"):
        drv.stop_wda() if remote else W.stop()
        if args.sub == "stop":
            print("stopped")
            return 0
    if args.sub in ("start", "restart"):
        drv.boot()
        drv.start_wda() if remote else W.start(drv.udid)
        print(f"WDA ready on :{W.PORT}")
    elif args.sub == "status":
        running = drv.wda_running() if remote else W.is_running()
        print("running" if running else "not running")
        return 0 if running else 1
    return 0


# ---------------- interaction primitives -----------------

def cmd_shot(args):
    drv = get_driver(_target(args))
    if args.out:
        p = drv.screenshot(Path(args.out))
    else:
        from .report import Run
        try:
            r = Run.current(args.run)
        except HarnessError:
            r = Run.new("adhoc", {"target": _target(args)})
        p = r.shot_path(args.name or "shot")
        drv.screenshot(p)
        r.log_step(args.name or "shot", args.note or "", p)
    print(p)
    if args.ocr:
        from .ocr import dump_text
        print(dump_text(p))
    return 0


def cmd_tap(args):
    drv = get_driver(_target(args))
    if args.count > 1:
        if args.duration:
            raise HarnessError("tap: --count and --duration do not go together")
        drv.multi_tap(args.x, args.y, args.count, interval=args.interval)
    else:
        drv.tap(args.x, args.y, duration=args.duration)
    return 0


def cmd_swipe(args):
    get_driver(_target(args)).swipe(args.x1, args.y1, args.x2, args.y2, duration=args.duration); return 0


def cmd_drag(args):
    get_driver(_target(args)).drag(args.x1, args.y1, args.x2, args.y2, hold=args.hold, duration=args.duration, settle=args.settle); return 0


def cmd_scroll(args):
    get_driver(_target(args)).scroll(args.direction, args.amount); return 0


def cmd_type(args):
    get_driver(_target(args)).type_text(args.text); return 0


def cmd_key(args):
    if args.count < 1:
        raise HarnessError("key: --count is at least 1")
    drv = get_driver(_target(args))
    for i in range(args.count):
        if i and args.interval:
            time.sleep(args.interval)
        drv.key(args.name)
    return 0


def cmd_home(args):
    get_driver(_target(args)).home(); return 0


def cmd_crown(args):
    target = _target(args)
    if target != "watch":
        print("the Digital Crown is on the watch: `th --target watch crown 0.5`", file=sys.stderr); return 2
    get_driver(target).crown(args.delta, velocity=args.velocity); return 0


def cmd_watch(args):
    from . import watch as W
    from . import xcode
    if args.sub == "pair":
        from .jobguard import refuse_inside_job_agent
        # another pair needs a watch agent started for it, which cannot happen inside the sandbox
        refuse_inside_job_agent("watch pair (another watch needs its own watch agent, which a job's agent cannot start)")
        from .build import BuildInfo
        bi = BuildInfo.load()
        cur = W.current_pair()
        model = args.model or (W.model_name(cur[0]) if cur else None)
        print(json.dumps(get_driver("watch").use_model(
            model, app_path=bi.app_path if bi else None, bundle_id=bi.bundle_id if bi else None,
            wrist=args.wrist, crown=args.crown, text_size=args.text_size, recreate=args.recreate), indent=1))
        print("Every command now drives this pair's phone. A new pair's phone has no fake CGM or pump yet "
              "(th flow add-cgm-sim, th flow add-pump-sim).")
    elif args.sub == "status":
        from .jobguard import inside_job_agent
        cur = W.current_pair()
        if not cur:
            print("pair: none in use (th watch pair [--model ...])")
        else:
            st = next(p["state"] for p in xcode.list_pairs().values() if p["watch"]["udid"] == cur[0])
            # a job's agent quotes what it sees in its notes, which go into reports: no UDIDs there
            ids = "" if inside_job_agent() else f", watch {cur[0]}, phone {cur[1]}"
            print(f"pair: {W.model_name(cur[0])}{ids} {st}")
        print(f"agent: {'running' if W.is_running() else 'not running (th watch agent start)'}")
        if W.is_running():
            print(f"front app: {W.call('state')}")
        if cur:
            print(_watch_link_line(args))
    elif args.sub == "link":
        from . import watchlink as WL
        r = _run_or_none(args)
        if args.blocked:
            if r is None:
                raise HarnessError("--blocked needs a run (--run DIR, or a current one)")
            for what in args.blocked:
                WL.record_blocked(r, what)
            print(f"recorded {len(args.blocked)} watch step(s) as blocked by the environment")
            if not args.record:
                return 0
        res = WL.check(r, system_log=args.system_log, since=_since(args.since))
        if args.json:
            print(json.dumps(res, indent=1))
        else:
            print(WL.summary_line(res))
            for line in res.get("evidence") or []:
                print(f"  {line}")
            for note in res.get("missing") or []:
                print(f"  (not read: {note})")
        if args.record:
            if r is None:
                raise HarnessError("--record needs a run (--run DIR, or a current one)")
            step = WL.record(r, res)
            print("recorded in the run: " + (f"step {step['action']}" if step else
                                             "run.json's watch_link" + (" (the step was already there)"
                                                                        if res.get("state") in WL.PROBLEM_STATES else "")))
    elif args.sub == "evidence":
        from .jobguard import refuse_inside_job_agent
        # slow (`log show` on both simulators) and outside the sandbox's reach; the job runs it after its agent
        refuse_inside_job_agent("watch evidence", "the job saves the watch link's evidence itself after the agent: "
                                "use `watch status` or `watch link`")
        from . import watchlink as WL
        r = _run(args)
        if not r.meta.get("watch"):
            print("this run did not use the watch: no watch link evidence")
            return 0
        if r.meta.get("status") == "failed" and not (r.path / WL.DIR_NAME / "pair-start.json").exists():
            print("this run failed before it launched the watch: no watch link evidence")
            return 0
        res = WL.collect(r)
        print(WL.summary_line(res))
        for line in res.get("evidence") or []:
            print(f"  {line}")
        for note in res.get("missing") or []:
            print(f"  (not saved: {note})")
        print(f"evidence: {r.path / WL.DIR_NAME}")
    elif args.sub == "settings":
        print(json.dumps(get_driver("watch").settings(wrist=args.wrist, crown=args.crown, text_size=args.text_size),
                         indent=1))
    elif args.sub == "model":
        cur = W.current_pair()
        print(f"in use: {W.model_name(cur[0]) if cur else 'none (th watch pair)'}")
        have = {dt["name"] for dt in xcode.watch_devicetypes()}
        by_size = [f"{m.split('(')[-1].rstrip(')')} = {m}" for m in W.SUGGESTED_MODELS if m in have]
        print("by size (what `--model 40mm` and so on pick; one per screen size Trio's Watch app lays out for): "
              + "; ".join(by_size))
        print(f"all: {'; '.join(sorted(have))}")
        print('start one with: th watch pair --model "<model>"')
    elif args.sub == "agent":
        if args.action != "status":
            from .jobguard import refuse_inside_job_agent
            # The job built and started the watch agent outside the sandbox; from inside it, stopping it works but
            # building or starting one does not, so the only possible outcome is a watch that cannot be driven.
            refuse_inside_job_agent(f"watch agent {args.action} (the job already started it; "
                                    "if `watch agent status` says not running, report that)")
        udid = W.watch_udid()
        if args.action == "build":
            print(W.build(udid))
        elif args.action == "start":
            W.pair(); W.start(W.watch_udid()); print("watch agent ready")
        elif args.action == "stop":
            W.stop(); print("stopped")
        elif args.action == "status":
            print("running" if W.is_running() else "not running"); return 0 if W.is_running() else 1
    return 0


def _run_or_none(args):
    try:
        return _run(args)
    except HarnessError:
        return None


def _since(text: str | None):
    if not text:
        return None
    from .applogs import parse_since
    return parse_since(text)


def _watch_link_line(args) -> str:
    """`watch status`'s link line: the cheap check (harness/watchlink.py), never an error."""
    from . import watchlink as WL
    try:
        return WL.summary_line(WL.check(_run_or_none(args)))
    except Exception as e:  # noqa: BLE001
        return f"link: unknown (the check failed: {type(e).__name__}: {e})"


def cmd_lock(args):
    target = norm_target(_target(args))
    if target != "sim":
        print("on a phone use `th device lock` / `th device unlock`", file=sys.stderr); return 2
    drv = get_driver(target)
    if args.sub == "status":
        locked = drv.is_locked(); print("locked" if locked else "unlocked"); return 0
    drv.lock() if args.sub == "lock" else drv.unlock()
    print(f"{args.sub}ed" if args.sub == "unlock" else "locked: `shot` now captures the Lock Screen (and Live Activities)")
    return 0


def cmd_tap_text(args):
    drv = get_driver(_target(args))
    x, y = drv.tap_text(args.text, exact=args.exact, index=args.index)
    print(f"tapped {args.text!r} at {x},{y}")
    return 0


def cmd_find(args):
    drv = get_driver(_target(args))
    nodes = drv.find(args.text, exact=args.exact)
    for n in nodes:
        print(json.dumps(n.to_dict()))
    if not nodes:
        from .ocr import find_text
        p = drv.screenshot(tmp_path("find.png"))
        for h in find_text(p, args.text):
            print(json.dumps({"ocr": h.text, "cx": h.center[0], "cy": h.center[1], "conf": h.conf}))
    return 0


def cmd_tree(args):
    drv = get_driver(_target(args))
    nodes = drv.ui_tree()
    if not nodes:
        print("(no accessibility tree for this target; use `th shot --ocr`)")
    for n in nodes:
        if args.filter and not n.matches(args.filter):
            continue
        if not args.all and not (n.label or n.identifier or n.value):
            continue
        print(f"{n.role:22} ({n.center[0]:5},{n.center[1]:5}) {n.w}x{n.h} {'' if n.enabled else '[disabled] '}"
              f"{n.label!r} {('id=' + n.identifier) if n.identifier else ''} {('val=' + n.value) if n.value else ''}")
    return 0


def cmd_wait_text(args):
    drv = get_driver(_target(args))
    ok = drv.wait_for_text(args.text, timeout=args.timeout)
    print("found" if ok else "not found")
    return 0 if ok else 1


def cmd_ocr(args):
    from .ocr import dump_text, find_text
    p = Path(args.image)
    if args.find:
        for h in find_text(p, args.find):
            print(json.dumps({"text": h.text, "cx": h.center[0], "cy": h.center[1], "conf": h.conf}))
    else:
        print(dump_text(p))
    return 0


# ---------------- runs / reports -----------------

def cmd_rounds(args):
    """Pump scenario rounds of a run (harness/rounds.py)."""
    from . import rounds
    from .report import Run
    run = Run.current(args.run)
    if args.sub == "next":
        from .jobguard import refuse_inside_job_agent
        refuse_inside_job_agent("rounds next", "it reinstalls the app and restarts faketandem, which the job set up "
                                "outside this sandbox; the job prepares the next round itself after your session ends")
        r = rounds.next_round(run.path)
        print(f"prepared round {run.meta['rounds']['current'] + 1}: {r['scenario']} ({r['setup']})")
        return 0
    if args.sub == "count":
        print(rounds.count(run.path))
        return 0
    if args.sub == "notes":
        print(rounds.agent_notes(run.path, job=not args.interactive))
        return 0
    if args.sub == "summaries":
        out = rounds.combine_summaries(run.path)
        if out:
            rounds.settle(run, final=True)    # the job is done: every round's verdict, or why it has none
        print(out or "a run of one scenario: nothing to combine")
        return 0
    r = rounds.state(run.path)
    if not r:
        print("a run of one pump scenario (or none)")
        return 0
    for k, x in enumerate(r["plan"]):
        mark = ">" if k == r["current"] else " "
        res = x.get("result") or {}
        print(f"{mark} {k + 1}. {x['scenario']:24} {x['setup']:8} {res.get('status', '')}")
    if r.get("reason"):
        print(f"chosen {r.get('by')}: {r['reason']}")
    return 0


def cmd_run(args):
    from .report import Run, CURRENT
    if args.sub == "new":
        from .build import BuildInfo
        bi = BuildInfo.load()
        meta = {"target": _target(args), "title": args.title or ""}
        if bi:
            meta["build"] = bi.__dict__
        r = Run.new(args.name, meta)
        print(r.path)
    elif args.sub == "current":
        print(Run.current().path)
    elif args.sub == "use":
        CURRENT.write_text(str(Path(args.path).resolve())); print(args.path)
    elif args.sub == "note":
        r = Run.current(args.run); r.log_step("note", args.text); print("ok")
    elif args.sub == "finish":
        from . import rounds
        r = Run.current(args.run)
        if rounds.state(r.path):
            rounds.finish(r, args.status, args.summary or "")
        else:
            r.finish(args.status, args.summary or "")
        print(r.path)
    elif args.sub == "list":
        for p in sorted(CONFIG.runs_dir.iterdir()):
            if p.is_dir():
                m = json.loads((p / "run.json").read_text()) if (p / "run.json").exists() else {}
                print(f"{p.name}  {m.get('status','?'):8} {m.get('target','?'):6} shots={len(list((p/'screenshots').glob('*.png')))}")
    elif args.sub == "steps":
        r = Run.current(args.run)
        for s in r.steps():
            print(f"{s['t'][11:19]} {s['action']:28} {s.get('note','')}  {s.get('screenshot','')}")
    return 0


def cmd_report(args):
    from .report import Run, render_html, post_to_pr
    r = Run.current(args.run)
    if args.sub == "html":
        print(render_html(r, Path(args.out) if args.out else None))
    elif args.sub == "pr":
        body = Path(args.body).read_text() if args.body else None
        print(post_to_pr(r, args.pr, mode=args.mode, columns=args.columns, max_shots=args.max_shots,
                         artifact_url=args.artifact_url, body=body))
    elif args.sub == "comment-md":
        from .report import comment_markdown, write_comment_file
        body = Path(args.body).read_text() if args.body else None
        md, files, urls = comment_markdown(r, columns=args.columns, max_shots=args.max_shots,
                                           artifact_url=args.artifact_url, body=body)
        print(write_comment_file(r, md, files, urls, args.artifact_url))
    elif args.sub == "markdown":
        from .report import render_markdown
        md, files = render_markdown(r, columns=args.columns, max_shots=args.max_shots, artifact_url=args.artifact_url)
        print(md); print(f"\n<!-- {len(files)} screenshots would be attached -->")
    return 0


def cmd_webui(args):
    from .jobguard import refuse_inside_job_agent
    refuse_inside_job_agent("trio-test-harness webui")
    from .webui import serve
    serve(args.host or CONFIG.get("TH_WEBUI_HOST") or "127.0.0.1",
          args.port or int(CONFIG.get("TH_WEBUI_PORT") or 8787), open_browser=args.open, token=args.token)
    return 0


def cmd_job(args):
    from . import jobrun
    return jobrun.main(args)


# ---------------- flows / tests -----------------

def cmd_flow(args):
    from .report import Run
    F = _app().flows
    drv = get_driver(_target(args))
    try:
        r = Run.current(args.run)
    except HarnessError:
        r = None
    if args.sub == "onboarding-walk":
        F.walk_onboarding(drv, r)
    elif args.sub == "add-cgm-sim":
        F.add_cgm_simulator(drv, r)
    elif args.sub == "add-pump-sim":
        F.add_pump_simulator(drv, r)
    elif args.sub == "back-home":
        F.back_to_home(drv)
    elif args.sub in ("dismiss", "settle"):
        print(F.settle(drv, r))
    elif args.sub == "at-home":
        ok = F.at_home(drv); print("home" if ok else "not home"); return 0 if ok else 1
    elif args.sub == "add-pod":
        from . import pod as P
        from .flows import omnipod as OP
        mode = args.mode or (P.record() or {}).get("mode") or "dash"
        status = OP.add_pod(drv, r, F, mode, timeout=args.timeout)
        for line in P.summary(status):
            print(line)
    elif args.sub in ("add-libre3", "add-g7"):
        from .cgmsim import module
        kind = args.sub.removeprefix("add-")
        if not hasattr(F, f"add_{kind}"):
            raise HarnessError(f"flow {args.sub} is for Trio; {F.NAME}'s screens are not driven yet")
        print("\n".join(module(kind).summary(getattr(F, f"add_{kind}")(drv, r))))
    elif args.sub in ("tandem-feature-flags", "tandem-feature-flag"):
        from .flows import tandemkit as TK
        if not args.here:
            if not args.from_pump_settings:
                F.open_pump_settings(drv, r)
            TK.open_feature_flags(drv, r)
        if args.sub == "tandem-feature-flags":
            TK.reveal_feature_flags(drv, r)
        else:
            changed = TK.set_feature_flag(drv, r, args.flag, not args.off)
            print(f"{TK.flag_title(args.flag, TK.known_flags(r))}: {'off' if args.off else 'on'}{'' if changed else ' (already)'}")
    return 0


WAIT_MAX = 280      # under the job agent's 5 min Bash timeout (ci/claude-sandbox.py)
LATE_WAIT = 10      # the longest wait once a job agent's time is up (its wrap-up time is for its summary)


def _agent_wait_cap(secs: float) -> float:
    """A job agent's wait cut to end where its time is up (TH_AGENT_DEADLINE, set by the job), or, past that, to
    LATE_WAIT; says so on stderr. Outside a job, `secs`."""
    try:
        left = float(os.environ["TH_AGENT_DEADLINE"]) - time.time()
    except (KeyError, ValueError):
        return secs
    cap = float(max(int(left), LATE_WAIT))   # whole seconds, as the agent reads them
    if secs <= cap:
        return secs
    print(f"wait: cut to {cap:g} s: " + ("this agent's time is up then" if left > LATE_WAIT else
          "this agent's time is up; wrap up and give your final answer"), file=sys.stderr, flush=True)
    return cap


GLOBAL_OPTIONS = ("--target", "--app", "--git-protocol")


def _wait_until(args) -> int:
    from . import waituntil as W
    argv = W.split_command(args.until)
    if "wait" in argv[:1] or "webui" in argv[:1]:
        raise HarnessError(f"wait --until: {argv[0]} cannot be the command it polls")
    timeout = WAIT_MAX if args.timeout is None else args.timeout
    if not 0 < timeout <= WAIT_MAX:
        raise HarnessError(f"wait: --timeout 1 to {WAIT_MAX} seconds per call (call it again to wait longer)")
    if args.every <= 0:
        raise HarnessError("wait: --every must be positive")
    timeout = _agent_wait_cap(timeout)
    # the outer command's own --target/--app lead, so one the polled command names itself wins
    carried = [x for name in ("target", "app", "git_protocol") if getattr(args, name, None)
               for x in (f"--{name.replace('_', '-')}", getattr(args, name))]
    cmd = carried + argv
    if args.note:
        _run(args).log_step("note", f"waiting up to {timeout:g} s for /{args.matches}/ from `{args.until}`: {args.note}")
    out = W.wait_until(lambda: W.capture(main, cmd), args.matches, timeout=timeout, every=args.every,
                       ignore_case=args.ignore_case, progress=lambda m: print(m, flush=True))
    if out.line is not None:
        print(out.line)
        print(f"matched after {out.elapsed:.0f} s ({out.attempts} runs)", file=sys.stderr)
        return 0
    tail = "\n".join(out.last_output.strip().splitlines()[-5:])
    print(f"wait: no line matching /{args.matches}/ from `{args.until}` in {timeout:g} s ({out.attempts} runs)."
          + (f"\nLast output:\n{tail}" if tail else "") + (f"\nLast error: {out.last_error}" if out.last_error else ""),
          file=sys.stderr)
    return 1


def hoist_global_options(argv: list[str]) -> list[str]:
    """--target, --app and --git-protocol, wherever the caller put them (`faketandem status --target sim`), moved in
    front of the subcommand, where argparse takes them; `--type -string`'s value, which argparse reads as an option,
    joined to it. Nothing after a bare `--` is touched."""
    heads: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            rest += argv[i:]
            break
        name = a.split("=", 1)[0]
        if name in GLOBAL_OPTIONS:
            if "=" in a:
                heads.append(a)
            elif i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                heads += [a, argv[i + 1]]
                i += 1
            else:
                raise HarnessError(f"{a} needs a value (sim | rooted-vnc | iphone-usb | watch for --target; trio | loop for --app)")
        elif a == "--type":
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            if nxt is None or (nxt.startswith("--")):
                raise HarnessError("--type needs a value (`sim defaults KEY VALUE --type string|int|float|bool`; "
                                   "`faketandem history --type BasalDelivery`)")
            rest.append(f"--type={nxt}")
            i += 1
        else:
            rest.append(a)
        i += 1
    return heads + rest


def cmd_wait(args):
    """Waits in the foreground, so a test can let a timeout pass. A job's agent must wait this way: Claude Code blocks a
    long `sleep`, and a background wait ends its one-shot session. With --until it polls a harness subcommand."""
    import time
    if args.until:
        if args.seconds is not None:
            raise HarnessError("wait: give N seconds or --until \"...\" --matches REGEX, not both")
        if not args.matches:
            raise HarnessError("wait --until needs --matches REGEX: the line of the command's output to wait for")
        return _wait_until(args)
    if args.seconds is None:
        raise HarnessError("wait: N seconds, or --until \"<subcommand>\" --matches REGEX")
    secs = args.seconds
    if not 0 < secs <= WAIT_MAX:
        raise HarnessError(f"wait: 1 to {WAIT_MAX} seconds per call (call it again to wait longer)")
    secs = _agent_wait_cap(secs)
    if args.note:
        _run(args).log_step("note", f"waiting {secs:g} s: {args.note}")
    end = time.monotonic() + secs
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(30.0, left))
        print(f"waited {secs - max(0.0, end - time.monotonic()):.0f} of {secs:g} s", flush=True)
    return 0


def cmd_version_check(args):
    """`th test version-check --scenarios FILE`: for each scenario, set the version mock, relaunch the app, read the
    version alert off the screen (and the Settings warning with --settings), compare with the scenario's `expect`."""
    from . import versionmock as VM
    from .report import Run, render_html
    a = _app()
    F = a.flows
    target = _target(args)
    drv = _versionmock_driver(target)
    bundle = _bundle_for(target)
    data, scenarios = VM.load_scenarios(Path(args.scenarios))
    if args.only:
        scenarios = [s for s in scenarios if s["name"] in set(args.only)]
        if not scenarios:
            raise HarnessError(f"--only: no scenario named {', '.join(args.only)}")
    if args.part:
        scenarios = VM.part(scenarios, args.part)
    # Into the current run (a job's, or one made with `run new`) unless --new-run or there is none: a job's report and
    # PR comment show only its own run. A run this command did not make is not finished by it.
    own = args.new_run
    r = None
    if not own:
        try:
            r = Run.current(args.run)
        except HarnessError:
            own = True
    if own:
        r = Run.new(args.name or f"version-check-{target}",
                    {"target": target, "app": a.key, "title": data.get("title") or f"{a.name} version check ({target})",
                     "scenarios": str(args.scenarios)})
    r.log_step("version-check", f"{len(scenarios)} scenario(s) from {args.scenarios}"
               + (f", part {args.part}" if args.part else "") + (" (expect_legacy)" if args.legacy else ""))
    if target == "sim":
        drv.boot()
        if not drv.is_installed(bundle):
            raise HarnessError(f"{a.name} is not installed on the simulator; run `th build && th install`")
    results = []
    try:
        token = None
        for i, sc in enumerate(scenarios):
            name = sc["name"]
            expect = (sc.get("expect_legacy") if args.legacy and "expect_legacy" in sc else sc.get("expect")) or {}
            spec = VM.spec_of(sc)
            # "reset": false keeps the previous scenario's token: the checker's cache from it stays (cache tests)
            state = VM.activate(spec, target=target, bundle_id=bundle, drv=drv, install_shim=(i == 0),
                                token=token if sc.get("reset") is False else None)
            token = state["token"]
            VM.relaunch(drv, target, bundle, a.name)
            time.sleep(args.settle)
            shot = r.shot_path(name)
            alert, reqs = VM.wait_for_result(drv, target, bundle, timeout=args.timeout, shot=shot)
            ok, why = VM.verdict(expect, alert)
            served = [f"{e.get('url', '').rsplit('/', 1)[-1]} {e.get('status', e.get('error', ''))}" for e in reqs]
            # expect.fetch: whether the app must ask for the blacklist this launch (default: when it is mocked); false
            # for a launch that should answer from the checker's cache
            fetched = VM.URLS["blacklist"] in [e.get("url") for e in reqs]
            want_fetch = expect.get("fetch", spec.get("blacklist") is not None or "blacklist" in (spec.get("fail") or []))
            if fetched != want_fetch and ("fetch" in expect or want_fetch):
                ok, why = False, why + ("; the app never fetched the mocked blacklist" if want_fetch else
                                        "; the app fetched the blacklist, expected its cached answer")
            note = (f"{'PASS' if ok else 'FAIL'} {name}: {VM.describe(spec)} → expected {expect.get('alert', 'none')}"
                    + (f" with {expect['message']!r}" if expect.get("message") else "") + f"; {why}")
            if sc.get("note"):
                note += f" ({sc['note']})"
            r.log_step(f"scenario-{name}", note, shot, scenario=name, ok=ok, alert=alert, served=served)
            log(note)
            if alert:
                F.settle(drv, None, labels=["OK"])
            if args.settings:
                F.open_settings(drv)
                time.sleep(3)
                warned = bool(drv.find(VM.SETTINGS_WARNING)) or drv.wait_for_text(VM.SETTINGS_WARNING, timeout=2)
                want = expect.get("alert") == "update-required"
                sok = warned == want
                ok = ok and sok
                F.step(r, drv, f"scenario-{name}-settings",
                       f"{'PASS' if sok else 'FAIL'} Settings: {'shows' if warned else 'no'} “{VM.SETTINGS_WARNING}”"
                       f" (expected {'it' if want else 'none'})")
            results.append({"name": name, "ok": ok, "why": why})
        failed = [x for x in results if not x["ok"]]
        summary = (f"{len(results) - len(failed)}/{len(results)} version-check scenarios as expected"
                   + (": failed " + ", ".join(x["name"] for x in failed) if failed else "."))
        if own:
            r.finish("passed" if not failed else "failed", summary)
        else:
            r.log_step("version-check-summary", summary)
    except Exception as e:  # noqa: BLE001
        F.step(r, drv, "failure", str(e)[:200])
        if own:
            r.finish("failed", f"{type(e).__name__}: {e}")
            render_html(r)
        raise
    finally:
        if not args.keep:
            VM.deactivate(target=target, drv=drv)
    for x in results:
        print(f"{'PASS' if x['ok'] else 'FAIL'}  {x['name']}: {x['why']}")
    print(render_html(r))
    print(r.path)
    return 0 if all(x["ok"] for x in results) else 1


def cmd_test(args):
    """Smoke test: launch the app, get to the home screen, add fake CGM + pump, screenshot everything."""
    if args.kind == "version-check":
        if not args.scenarios:
            raise HarnessError("test version-check needs --scenarios FILE (e.g. harness/scenarios/versionmock-branch-sha.json)")
        return cmd_version_check(args)
    from .report import Run, render_html
    from .build import BuildInfo
    a = _app()
    F = a.flows
    target = _target(args)
    bi = BuildInfo.load()
    bundle = bi.bundle_id if bi else CONFIG.bundle_id(target)
    r = Run.new(args.name or (f"smoke-{target}" if a.key == "trio" else f"{a.key}-smoke-{target}"),
                {"target": target, "app": a.key, "build": bi.__dict__ if bi else {}, "title": f"{a.name} smoke test ({target})"})
    drv = get_driver(target)
    try:
        if target == "sim":
            drv.boot()
            if not drv.is_installed(bundle):
                raise HarnessError(f"{a.name} is not installed on the simulator; run `th build && th install`")
            if args.preseed:
                F.preseed_simulator(drv, bundle)
            drv.launch(bundle)
        elif target == "rooted-vnc":
            drv.unlock()
            from . import devices as D
            D.ssh_launch(bundle)
        else:
            drv.boot(); drv.open_app_via_spotlight(a.name)
        time.sleep(4)
        F.step(r, drv, "launch", f"{a.name} launched")
        F.dismiss_dialogs(drv, ["OK", "Continue", "Dismiss"])
        if not F.at_home(drv):
            F.walk_onboarding(drv, r)
        F.step(r, drv, "home", "Home screen reached")
        if args.devices:
            F.add_cgm_simulator(drv, r)
            F.back_to_home(drv)
            if target == "sim" and F.give_cgm_glucose(drv, bundle):
                time.sleep(6)
                F.settle(drv, r)
            F.add_pump_simulator(drv, r)
            F.back_to_home(drv)
            time.sleep(3)
            F.step(r, drv, "home-with-devices", f"Home with {F.CGM_SIMULATOR} + {F.PUMP_SIMULATOR}")
        r.finish("passed", f"{a.name} launched and reached the home screen" + (" with fake CGM and pump configured." if args.devices else "."))
    except Exception as e:  # noqa: BLE001
        F.step(r, drv, "failure", str(e)[:200])
        r.finish("failed", f"{type(e).__name__}: {e}")
        render_html(r)
        raise
    print(render_html(r))
    print(r.path)
    return 0


# ---------------- argparse -----------------

def build_parser() -> argparse.ArgumentParser:
    from . import apps
    from .faketandem import SCENARIOS
    from . import ftcli as FTC
    p = argparse.ArgumentParser(prog="trio-test-harness", description="Trio / Loop test harness toolbox (short alias: th)",
                                epilog="--target, --app and --git-protocol are accepted before or after the subcommand.")
    p.add_argument("--target", help="sim | rooted-vnc | iphone-usb | watch (aliases: device=rooted-vnc, mirror=iphone-usb; default $TH_TARGET or sim)")
    p.add_argument("--app", choices=sorted(apps.APPS),
                   help="the app under test: trio or loop (LoopWorkspace); default $TH_APP, else trio")
    p.add_argument("--git-protocol", choices=["ssh", "https"],
                   help="how git reaches GitHub: ssh (key in ssh-agent) or https (gh CLI login); default $TH_GIT_PROTOCOL or ssh")
    sp = p.add_subparsers(dest="cmd", required=True)

    sp.add_parser("doctor", help="check the environment").set_defaults(fn=cmd_doctor)

    b = sp.add_parser("build", help="check out + build the app (Trio, or Loop with --app loop)")
    b.add_argument("--branch", help="branch | owner/repo@branch | URL#branch")
    b.add_argument("--pr", help="PR number | owner/repo#N | PR URL")
    b.add_argument("--repo", help="GitHub owner/repo to fetch --branch from (default: the checkout's origin)")
    b.add_argument("--trio-branch", help="for submodule PRs: the branch of the app's repo (Trio, LoopWorkspace) that pins "
                                         "that submodule")
    from .build import CHERRY_PICK_HELP
    b.add_argument("--cherry-pick", action="append", metavar="SPEC", help=CHERRY_PICK_HELP)
    from .build import SUBMODULE_CHERRY_PICK_HELP
    b.add_argument("--submodule-cherry-pick", action="append", metavar="SPEC", help=SUBMODULE_CHERRY_PICK_HELP)
    b.add_argument("--in-place", help="build this existing checkout as-is (e.g. ~/repos/Trio or ~/repos/LoopWorkspace with "
                                      "local changes)")
    b.add_argument("--submodule", action="append", default=[], help="NAME@REF | NAME@pr/N | NAME=URL#REF (repeatable)")
    b.add_argument("--configuration", default="Debug")
    b.add_argument("--clean", action="store_true")
    b.add_argument("--trollstore", action="store_true", help="device: ad-hoc sign and package an .ipa for TrollStore")
    b.add_argument("--xcode", action="store_true",
                   help="device build signed with your team (ConfigOverride.xcconfig / TH_DEVELOPER_TEAM), like Xcode; "
                        "for `th install --xcode` on a non-jailbroken iPhone")
    b.add_argument("--no-fetch", action="store_true", help="skip submodule sync")
    b.add_argument("--checkout-only", action="store_true")
    b.add_argument("--o5-data", action="store_true",
                   help="simulator: compile the pod emulator's Omnipod 5 registration data into OmnipodKit, as "
                        "trio-test-e2e --pump pod-o5 does (an Omnipod DASH pod needs no special build)")
    b.set_defaults(fn=cmd_build)

    i = sp.add_parser("install", help="install the last build")
    # not --app: that is th's own option (trio | loop), and a subcommand option of the same name would override it
    i.add_argument("--app-path", help="the .app to install (default: the last build's)"); i.add_argument("--ipa"); i.add_argument("--reinstall", action="store_true")
    i.add_argument("--trollstore", action="store_true"); i.add_argument("--appsync", action="store_true",
                   help="device: install the ad-hoc IPA with pymobiledevice3 (phone has AppSync Unified)")
    i.add_argument("--xcode", action="store_true",
                   help="install a `th build --xcode` build with Xcode's devicectl: any iPhone with Developer Mode, "
                        "unlocked; no jailbreak")
    i.add_argument("--device", help="Xcode installs: UDID or name of the iPhone (default $TH_XCODE_DEVICE, else the "
                                    "only paired iPhone on USB)")
    i.add_argument("--open-on-device", action="store_true",
                                                                          help="type the TrollStore link into Safari via VNC")
    i.add_argument("--serve-seconds", type=int, default=600)
    i.set_defaults(fn=cmd_install)

    l = sp.add_parser("launch", help="launch the app")
    l.add_argument("--bundle-id"); l.add_argument("--preseed-onboarding", action="store_true")
    l.add_argument("--via", choices=["auto", "ssh", "vnc", "devicectl"], default="auto")
    l.add_argument("--app-name", help="the name Spotlight finds it by (default: Trio / Loop)")
    l.add_argument("--resume", action="store_true",
                   help="sim/watch: bring the running app back to the front as it was, without restarting it "
                        "(on the watch, like raising the wrist after `home`)")
    l.set_defaults(fn=cmd_launch)

    ft = sp.add_parser("faketandem", help="the Tandem Mobi emulator a --pump faketandem build talks to: start/stop it, "
                                          "read what the pump holds, make it act (harness/faketandem.py)")
    fts = ft.add_subparsers(dest="sub", required=True)
    fst = fts.add_parser("start", help="start one for this checkout (stopping any running one)")
    fst.add_argument("--setup", choices=["preseed", "walk"], default="preseed",
                     help="preseed: holds a long-term key, for an app seeded as paired (--seed); walk: waits to be "
                          "paired, at the double-tap step")
    fst.add_argument("--scenario", metavar="NAME|FILE", help="pump use replayed before the app connects: a preset ("
                                                             + ", ".join(SCENARIOS) + ") or a scenario JSON file")
    fst.add_argument("--ref", help="faketandem branch/tag/sha to build (default $TH_FAKETANDEM_REF, else main)")
    fst.add_argument("--seed", action="store_true", help="with --setup preseed: seed the installed app as paired")
    fsp = fts.add_parser("stop"); fsp.add_argument("--save", action="store_true",
                                                   help="first keep its state, history, request log and log in the run")
    fsp.add_argument("--run")
    fts.add_parser("seed", help="seed the installed app (simulator) as paired with the running faketandem")
    fss2 = fts.add_parser("status", help="what the pump holds: pairing, basal, IOB, last bolus, reservoir")
    fss2.add_argument("--json", action="store_true", help="faketandem's whole state snapshot")
    fss2.add_argument("--field", metavar="A.B.C", help="one field of the snapshot by dotted path (a list item by "
                                                       "index, basal.temp_active, history.count); prints just the value")
    fpa = fts.add_parser("pairing", help="print the pairing state, or set it: PairStep1 = the double-tap step, "
                                         "PairStep2 = the pump shows its code, NotDiscoverable")
    fpa.add_argument("state", nargs="?", choices=["NotDiscoverable", "PairStep1", "PairStep2"])
    fhi = fts.add_parser("history", help="the pump's history log: dose records, or --all; --type/--last/--since filter")
    fhi.add_argument("--all", action="store_true", help="every record as JSON, BasalDelivery included"); fhi.add_argument("--limit", type=int, default=5000)
    fhi.add_argument("--type", action="append", metavar="TYPE", help="only records of this type, e.g. BasalDelivery "
                                                                      "(case-insensitive, repeatable or comma-separated)")
    fhi.add_argument("--last", type=int, metavar="N", help="only the last N of those")
    fhi.add_argument("--since", metavar="WHEN", help="a sequence number, or 10m, 2h, an ISO time")
    fhi.add_argument("--json", action="store_true", help="the filtered records as JSON")
    fhi.add_argument("--count", action="store_true", help="print only how many records match")
    fsc = fts.add_parser("scenario", help="replay pump use over its past (refused while the app is connected)")
    fsc.add_argument("scenario", metavar="NAME|FILE", help="a preset (" + ", ".join(SCENARIOS) + ") or a scenario JSON file")
    fap = fts.add_parser("api", help="any request to faketandem's HTTP API, e.g. POST /api/state/bolus/start "
                                     "'{\"units\": 1.5}' (see faketandem's README)")
    fap.add_argument("method", choices=["GET", "POST", "PUT", "PATCH", "DELETE", "get", "post", "put", "patch", "delete"])
    fap.add_argument("path"); fap.add_argument("body", nargs="?")
    fap.add_argument("--field", metavar="A.B.C", help="print one field of the answer by dotted path")
    FTC.add_parsers(fts)
    ft.set_defaults(fn=cmd_faketandem)

    pd = sp.add_parser("pod", help="the Omnipod emulator a --pump pod-dash|pod-o5 run talks to (LoopKit/pod): start/stop "
                                   "it, read what the pod holds, make it act (harness/pod.py)")
    from . import podcli as PDC
    PDC.add_parsers(pd.add_subparsers(dest="sub", required=True))
    pd.set_defaults(fn=cmd_pod)
    l3 = sp.add_parser("libre3", help="the FreeStyle Libre 3 emulator a --cgm libre3 run reads from (LoopKit/libre3sim): "
                                      "start/stop it, set its glucose, make it disconnect or end (harness/libre3.py)")
    from . import libre3cli as L3C
    L3C.add_parsers(l3.add_subparsers(dest="sub", required=True))
    l3.set_defaults(fn=cmd_libre3)
    g7 = sp.add_parser("g7", help="the Dexcom G7 emulator a --cgm g7 run reads from (LoopKit/g7sim): start/stop it, set "
                                  "its glucose, take it out of range, break its bond, make it fail or expire (harness/g7.py)")
    from . import g7cli as G7C
    G7C.add_parsers(g7.add_subparsers(dest="sub", required=True))
    g7.set_defaults(fn=cmd_g7)

    ns = sp.add_parser("nightscout", help="the Nightscout a --nightscout run uploads to: start/stop it, connect Trio, read "
                                          "what it holds and every request it got, make uploads fail (harness/nightscout.py)")
    from . import nightscoutcli as NSC
    NSC.add_parsers(ns.add_subparsers(dest="sub", required=True))
    ns.set_defaults(fn=cmd_nightscout)

    fi = sp.add_parser("faceid", help="simulator Face ID: enroll a face (trio-test-e2e does at launch), then answer an "
                                      "app's Face ID prompt (a bolus) with match or nomatch")
    fi.add_argument("action", choices=["enroll", "unenroll", "match", "nomatch"]); fi.set_defaults(fn=cmd_faceid)

    dc = sp.add_parser("docs", help="search / browse the app's docs (triodocs.org; with --app loop, LoopDocs) as text: "
                                    "search, toc, page",
                       description=_docs_doc(), formatter_class=argparse.RawDescriptionHelpFormatter)
    dcs = dc.add_subparsers(dest="sub", required=True)
    d1 = dcs.add_parser("search", help="best-matching sections, with links and snippets")
    d1.add_argument("query", nargs="+"); d1.add_argument("-n", "--limit", type=int, default=8)
    d2 = dcs.add_parser("toc", help="every page as a tree"); d2.add_argument("--depth", type=int, help="only this many levels")
    d3 = dcs.add_parser("page", help="a page (or one #section) as text")
    d3.add_argument("ref", help="path (settings/…/) or a URL on the docs site; #anchor for one section")
    dc.set_defaults(fn=cmd_docs)
    bz = sp.add_parser("busy", help="who is driving each target (the device lock; the only thing that counts)",
                       description=_busy_doc(), formatter_class=argparse.RawDescriptionHelpFormatter)
    bz.set_defaults(fn=cmd_busy)
    lg = sp.add_parser("logs", help="the installed app's logs: Trio's, TandemKit's, the device log and the watch's "
                                    "(filter, tail, save); Loop: TandemKit's and the device log",
                       description=_applogs_doc(),
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    lg.add_argument("which", nargs="*", metavar="{trio,tandem,device,watch,flexkit,all}",
                    help="which log(s), several or comma-separated allowed (default all, merged by time); "
                         "device: every pump and CGM driver's entries")
    lg.add_argument("-g", "--grep", metavar="REGEX", help="only entries matching (Python regex; multi-line entries match as a whole)")
    lg.add_argument("-i", "--ignore-case", action="store_true")
    lg.add_argument("--since", metavar="WHEN", help="30s, 10m, 2h, 1d, or an ISO time")
    lg.add_argument("--level", type=_level_name, choices=["info", "warning", "error"], help="at least this level (warn = warning)")
    lg.add_argument("-n", "--lines", type=int, default=200, help="last N entries (default 200; 0 = all)")
    lg.add_argument("--count", action="store_true", help="print only how many entries match (all of them, not the last -n)")
    lg.add_argument("--summary", action="store_true", help="each log: how many entries, from when to when")
    lg.add_argument("--files", dest="summary", action="store_true", help=argparse.SUPPRESS)
    lg.add_argument("--save", action="store_true", help="write each log as text into the current run's logs/ "
                                                        "(read them with Read/Grep)")
    lg.add_argument("--run", help="run dir for --save (default: $TH_RUN / the current run)")
    lg.add_argument("--bundle-id", help="default: the last build's, else the target's")
    lg.set_defaults(fn=cmd_logs)

    lp = sp.add_parser("oref", help="Trio: force one oref cycle (the home screen's pull-down) and check from Trio's log "
                                    "that it went through: glucose, determination, and the enactment where the dosing "
                                    "mode enacts (exit 1 if not)",
                       description=_oref_doc(), formatter_class=argparse.RawDescriptionHelpFormatter)
    lp.add_argument("--no-trigger", action="store_true", help="check the latest cycle in the log, forcing nothing")
    lp.add_argument("--wait", action="store_true", help="Open Loop, where Trio offers no forced cycle: wait for its next "
                                                        "one instead of checking the latest")
    lp.add_argument("--timeout", type=float, default=60,
                    help="seconds a cycle may take to finish (default 60; with the wait for Trio's 3-minute loop "
                         "interval the command stays under a job agent's 5-minute command limit)")
    lp.add_argument("--run", help="record it in this run (default: $TH_RUN / the current run)")
    lp.add_argument("--bundle-id", help="default: the app as installed")
    lp.set_defaults(fn=cmd_oref)
    def _debug_parser(name, **kw):
        q = sp.add_parser(name, description=_appdebug_doc(), formatter_class=argparse.RawDescriptionHelpFormatter, **kw)
        q.add_argument("--bundle-id", help="default: the app as installed (simulator) / the last build's (phone)")
        q.add_argument("--run", help="run dir for --save (default: $TH_RUN / the current run)")
        return q
    ol = _debug_parser("oslog", help="the system log of the app's process (all its frameworks): show, record, enable debug")
    ol.add_argument("--since", default="10m", help="30s, 10m, 2h, 1d or an ISO time (default 10m)")
    ol.add_argument("--level", choices=["default", "info", "debug"], help="include info / debug messages (default info; "
                    "--stream: debug)")
    ol.add_argument("--subsystem", help="only this subsystem (prefix), e.g. com.jwoglom.TandemKit")
    ol.add_argument("--all", action="store_true", help="include Apple's frameworks (com.apple.*: UIKit, CoreData, ...)")
    ol.add_argument("-g", "--grep", metavar="REGEX", help="only messages (or categories) matching"); ol.add_argument("-i", "--ignore-case", action="store_true")
    ol.add_argument("-n", "--lines", type=int, default=200, help="last N entries (default 200; 0 = all)")
    ol.add_argument("--stream", type=float, metavar="SECONDS", help="simulator: record the live log this long instead")
    ol.add_argument("--enable-debug", action="store_true", help="simulator: keep the app's and TandemKit's (or "
                    "--subsystem's) debug messages from now on")
    ol.add_argument("--disable-debug", action="store_true", help="simulator: back to the default")
    ol.add_argument("--save", action="store_true", help="write every matching entry into the run's logs/")
    ol.set_defaults(fn=cmd_oslog)
    cr = _debug_parser("crashes", help="the app's crash reports: exception, reason, crashed thread; --save into the run")
    cr.add_argument("--since", help="default: the run's start, else 1d")
    cr.add_argument("--frames", type=int, default=12, help="crashed thread frames to show (default 12)")
    cr.add_argument("--save", action="store_true", help="copy new ones (identifiers removed) into the run's crashes/, "
                    "one run step each")
    cr.set_defaults(fn=cmd_crashes)
    fs = _debug_parser("files", help="files in the app's Documents/ (Trio: OpenAPS JSON state): ls, cat")
    fss = fs.add_subparsers(dest="sub", required=True)
    fss.add_parser("ls", help="list (recursive)").add_argument("path", nargs="?", default="")
    fc = fss.add_parser("cat", help="print one; property lists as JSON"); fc.add_argument("path")
    fc.add_argument("--save", action="store_true", help="write it into the run's files/ instead")
    fs.set_defaults(fn=cmd_files, save=False)
    pf = _debug_parser("perf", help="CPU and memory of the running app; --watch to sample, --leaks (simulator)")
    pf.add_argument("--watch", type=float, metavar="SECONDS", help="keep sampling this long")
    pf.add_argument("--interval", type=float, default=5, help="seconds between samples (default 5)")
    pf.add_argument("--leaks", action="store_true", help="simulator: leaked allocations (`leaks`), by type")
    pf.add_argument("--save", action="store_true", help="append the samples to the run's perf.csv and note them as a step")
    pf.set_defaults(fn=cmd_perf)
    db = sp.add_parser("db", help="the app's local database (Core Data SQLite store) on the simulator: query or change it",
                       description=_appdb_doc(), formatter_class=argparse.RawDescriptionHelpFormatter)
    dbs = db.add_subparsers(dest="sub", required=True)
    dbs.add_parser("stores", help="the SQLite files in the app's containers (* = the app's store)")
    dbs.add_parser("tables", help="tables and row counts")
    dbs.add_parser("schema", help="a table's columns").add_argument("table")
    dq = dbs.add_parser("query", help="run a read-only SELECT"); dq.add_argument("sql")
    dq.add_argument("--json", action="store_true", help="rows as JSON objects")
    de = dbs.add_parser("exec", help="change the store: terminates the app, backs the store up into the run, runs the "
                                     "SQL in one transaction, relaunches")
    de.add_argument("sql"); de.add_argument("--no-relaunch", dest="relaunch", action="store_false")
    de.add_argument("--run", help="run dir for the backup and the step (default: $TH_RUN / the current run)")
    for sub in dbs.choices.values():
        sub.add_argument("--store", help="another store: file name or path ending (`th db stores`)")
        sub.add_argument("--bundle-id", help="default: the last simulator build's, else the app's")
    db.set_defaults(fn=cmd_db)
    s = sp.add_parser("sim", help="simulator management"); ss = s.add_subparsers(dest="sub", required=True)
    for name in ("list", "runtimes", "boot", "shutdown", "erase"):
        ss.add_parser(name)
    ir = ss.add_parser("install-runtime"); ir.add_argument("version", nargs="?")
    ir.add_argument("--platform", default="iOS", choices=["iOS", "watchOS"], help="both apps need both: their schemes embed a Watch app")
    c = ss.add_parser("container"); c.add_argument("--bundle-id")
    d = ss.add_parser("defaults"); d.add_argument("key"); d.add_argument("value"); d.add_argument("--type", default="-string", type=_defaults_type, metavar="{string,int,float,bool}",
                   help="the defaults type, with or without the dash: string (default), int, float, bool")
    d.add_argument("--bundle-id")
    ou = ss.add_parser("openurl"); ou.add_argument("url")
    s.set_defaults(fn=cmd_sim)

    dv = sp.add_parser("device", help="physical iPhone utilities"); ds = dv.add_subparsers(dest="sub", required=True)
    ds.add_parser("list"); ds.add_parser("wake"); ds.add_parser("lock", help="press power: lock the phone to screenshot the Lock Screen / Live Activity"); ds.add_parser("unlock"); ds.add_parser("mirror-status"); ds.add_parser("diag"); ds.add_parser("vnc-restart"); ds.add_parser("apps")
    sshp = ds.add_parser("ssh", help="run a command on the phone over SSH"); sshp.add_argument("cmd", nargs="+"); sshp.add_argument("--timeout", type=int, default=60)
    kp = ds.add_parser("kill"); kp.add_argument("name")
    vc = ds.add_parser("vnc-check"); vc.add_argument("--out")
    si = ds.add_parser("serve-ipa"); si.add_argument("ipa"); si.add_argument("--serve-seconds", type=int, default=600)
    dv.set_defaults(fn=cmd_device)

    dm = sp.add_parser("daemon", help="persistent driver connection reused by all commands"); dms = dm.add_subparsers(dest="sub", required=True)
    st = dms.add_parser("start"); st.add_argument("--foreground", action="store_true")
    dms.add_parser("stop"); dms.add_parser("status")
    dms.add_parser("restart", help="stop and start it; in a job's agent, a new driver (and WebDriverAgent restarted) "
                                   "inside the running daemon, which stays up")
    dm.set_defaults(fn=cmd_daemon)

    wd = sp.add_parser("wda", help="WebDriverAgent runner for the simulator"); wds = wd.add_subparsers(dest="sub", required=True)
    for name in ("build", "start", "stop", "restart", "status"):
        wds.add_parser(name)
    wd.set_defaults(fn=cmd_wda)

    sh = sp.add_parser("shot", help="screenshot into the current run"); sh.add_argument("--name"); sh.add_argument("--note")
    sh.add_argument("--out"); sh.add_argument("--run"); sh.add_argument("--ocr", action="store_true"); sh.set_defaults(fn=cmd_shot)

    t = sp.add_parser("tap", help="tap at screenshot pixels; --count 2/3 for a double/triple tap, sent as one gesture")
    t.add_argument("x", type=int); t.add_argument("y", type=int); t.add_argument("--duration", type=float, default=0)
    t.add_argument("--count", type=int, default=1, help="taps in one gesture (2 = double tap, 3 = triple tap)")
    t.add_argument("--interval", type=float, default=0.1, help="seconds between the taps of a --count gesture")
    t.set_defaults(fn=cmd_tap)
    sw = sp.add_parser("swipe"); [sw.add_argument(n, type=int) for n in ("x1", "y1", "x2", "y2")]; sw.add_argument("--duration", type=float, default=0.3); sw.set_defaults(fn=cmd_swipe)
    dg = sp.add_parser("drag", help="long-press then move (SwiftUI drag & drop / reorder)"); [dg.add_argument(n, type=int) for n in ("x1", "y1", "x2", "y2")]
    dg.add_argument("--hold", type=float, default=0.8); dg.add_argument("--duration", type=float, default=0.8); dg.add_argument("--settle", type=float, default=0.5); dg.set_defaults(fn=cmd_drag)
    sc = sp.add_parser("scroll"); sc.add_argument("direction", choices=["up", "down", "left", "right"])
    sc.add_argument("--amount", type=float, default=0.5,
                    help="up/down: how far, as a fraction of the screen's height (default 0.5, half of it), or in "
                         "pixels from 50; past 70%% of the screen it takes several swipes")
    sc.set_defaults(fn=cmd_scroll)
    ty = sp.add_parser("type"); ty.add_argument("text"); ty.set_defaults(fn=cmd_type)
    k = sp.add_parser("key", help="press a key (backspace, return, ...); --count N presses it N times")
    k.add_argument("name"); k.add_argument("--count", type=int, default=1, help="presses (e.g. 12 backspaces)")
    k.add_argument("--interval", type=float, default=0.05, help="seconds between presses")
    k.set_defaults(fn=cmd_key)
    sp.add_parser("home").set_defaults(fn=cmd_home)
    cr = sp.add_parser("crown", help="--target watch: turn the Digital Crown (1.0 = one full turn, negative = the other way)")
    cr.add_argument("delta", type=float); cr.add_argument("--velocity", type=float, help="turns per second")
    cr.set_defaults(fn=cmd_crown)
    wt = sp.add_parser("watch", help="watch simulator paired with the sim, and its input agent (harness/watch.py)")
    wts = wt.add_subparsers(dest="sub", required=True)
    def watch_settings_args(sp_):
        sp_.add_argument("--wrist", choices=["left", "right"])
        sp_.add_argument("--crown", choices=["left", "right"], help="the side the Digital Crown is on")
        sp_.add_argument("--text-size", metavar="SIZE", help="default, extra-small … extra-extra-extra-large, "
                         "accessibility-medium … accessibility-extra-extra-extra-large")
    wpr = wts.add_parser("pair", help="start the phone + watch simulator pair for a watch model (each model has its own "
                                      "phone, created on first use): shuts down the pair in use, boots this one, installs "
                                      "the last build where missing, launches the Watch app and then the phone app; every "
                                      "command then drives this pair")
    wpr.add_argument("--model", help='watch size or model: 40mm, 41mm, 42mm, 44mm, 45mm, 46mm, 49mm (or ultra), or a name '
                                     'from `th watch model` (default: the pair in use, else TH_WATCH_SIM_DEVICE)')
    wpr.add_argument("--recreate", action="store_true", help="delete the pair's two simulators and make new ones (their "
                                                              "apps and data go)")
    watch_settings_args(wpr)
    wst = wts.add_parser("status", help="the pair, the watch agent, the Watch app in front, and whether the phone–watch "
                                        "link holds (`link:`; see `watch link`)")
    wst.add_argument("--run", help="the run whose start the link check reads from (default: the current run)")
    wl = wts.add_parser("link", help="whether the phone–watch link held since the run started: the app's watch-session "
                                     "lines, the pair's state, the Watch app's install state (harness/watchlink.py). "
                                     "Read-only, so a job's agent may run it")
    wl.add_argument("--run", help="the run (default: the current run)")
    wl.add_argument("--since", help="look from this time instead of the run's start: 30m, 2h or an ISO time")
    wl.add_argument("--system-log", action="store_true", help="also the phone's wcd lines in the system log (20 s to "
                                                              "minutes; always for Loop, which logs nothing itself)")
    wl.add_argument("--record", action="store_true", help="write the result into the run: run.json's watch_link and, "
                                                          "when the link is lost, one step (once per run)")
    wl.add_argument("--blocked", action="append", metavar="STEP", help="record a watch step the lost link kept from "
                                                                       "running (repeatable)")
    wl.add_argument("--json", action="store_true")
    we = wts.add_parser("evidence", help="save the phone–watch link's evidence into the run's watch-link/: both "
                                         "simulators' WatchConnectivity system logs, the pair's state, the app's "
                                         "watch-session lines, and the link's state (the job runs it after its agent)")
    we.add_argument("--run", help="the run (default: the current run)")
    ws = wts.add_parser("settings", help="wrist, crown side and text size; with none given, prints them. The Watch app "
                                         "in front is relaunched to read them (no simulator restart)")
    watch_settings_args(ws)
    wts.add_parser("model", help="list the watch models (start one with `th watch pair --model`)")
    wa = wts.add_parser("agent", help="the XCUITest agent that taps, reads the tree and turns the crown")
    wa.add_argument("action", choices=["build", "start", "stop", "status"])
    wt.set_defaults(fn=cmd_watch)
    for name, helptext in (("lock", "lock the simulator: `shot` then captures the Lock Screen and Live Activities"),
                           ("unlock", "unlock the simulator after `lock`")):
        sp.add_parser(name, help=helptext).set_defaults(fn=cmd_lock, sub=name)
    sp.add_parser("locked", help="print whether the simulator is locked").set_defaults(fn=cmd_lock, sub="status")
    tt = sp.add_parser("tap-text", help="tap element by label/id (accessibility tree, OCR fallback)")
    tt.add_argument("text"); tt.add_argument("--exact", action="store_true"); tt.add_argument("--index", type=int, default=0); tt.set_defaults(fn=cmd_tap_text)
    f = sp.add_parser("find"); f.add_argument("text"); f.add_argument("--exact", action="store_true"); f.set_defaults(fn=cmd_find)
    tr = sp.add_parser("tree", help="dump accessibility tree (simulator)"); tr.add_argument("--filter"); tr.add_argument("--all", action="store_true"); tr.set_defaults(fn=cmd_tree)
    wt = sp.add_parser("wait-text"); wt.add_argument("text"); wt.add_argument("--timeout", type=float, default=20); wt.set_defaults(fn=cmd_wait_text)
    oc = sp.add_parser("ocr", help="OCR an image file"); oc.add_argument("image"); oc.add_argument("--find"); oc.set_defaults(fn=cmd_ocr)

    r = sp.add_parser("run", help="test-run bookkeeping"); rs = r.add_subparsers(dest="sub", required=True)
    rn = rs.add_parser("new"); rn.add_argument("name"); rn.add_argument("--title")
    rs.add_parser("current"); rs.add_parser("list")
    ru = rs.add_parser("use"); ru.add_argument("path")
    rno = rs.add_parser("note"); rno.add_argument("text"); rno.add_argument("--run")
    rf = rs.add_parser("finish"); rf.add_argument("status", choices=["passed", "failed", "partial"]); rf.add_argument("--summary"); rf.add_argument("--run")
    rst = rs.add_parser("steps"); rst.add_argument("--run")
    r.set_defaults(fn=cmd_run)

    rd = sp.add_parser("rounds", help="pump scenario rounds of a run: status, next (prepare the next scenario: "
                                      "a new faketandem and a reinstalled app), count, notes, summaries")
    rds = rd.add_subparsers(dest="sub", required=True)
    for name in ("status", "next", "count", "summaries"):
        rds.add_parser(name).add_argument("--run")
    rdn = rds.add_parser("notes"); rdn.add_argument("--run")
    rdn.add_argument("--interactive", action="store_true", help="for a session that runs `rounds next` itself")
    rd.set_defaults(fn=cmd_rounds)

    rp = sp.add_parser("report", help="render/post reports"); rps = rp.add_subparsers(dest="sub", required=True)
    rh = rps.add_parser("html"); rh.add_argument("--run"); rh.add_argument("--out")
    rpr = rps.add_parser("pr"); rpr.add_argument("pr"); rpr.add_argument("--run"); rpr.add_argument("--mode", choices=["comment", "description"], default="comment")
    rpr.add_argument("--columns", type=int, default=3); rpr.add_argument("--max-shots", type=int)
    rpr.add_argument("--artifact-url", help="claude.ai artifact link to include in the comment")
    rpr.add_argument("--body", metavar="FILE", help="post this markdown instead of the generated summary; the run's "
                     "screenshots it shows as ![caption](./screenshots/NNN.png) are attached")
    rcm = rps.add_parser("comment-md", help="write the run's comment.md without posting it, its screenshots uploaded "
                                             "where TH_UPLOAD_TOKEN allows (CI attaches it to the run)")
    rcm.add_argument("--run"); rcm.add_argument("--columns", type=int, default=3); rcm.add_argument("--max-shots", type=int)
    rcm.add_argument("--artifact-url"); rcm.add_argument("--body", metavar="FILE", help="this markdown instead of the generated summary")
    rm = rps.add_parser("markdown", help="preview the PR comment body"); rm.add_argument("--run"); rm.add_argument("--columns", type=int, default=3)
    rm.add_argument("--max-shots", type=int); rm.add_argument("--artifact-url")
    rp.set_defaults(fn=cmd_report)

    wu = sp.add_parser("webui", help="browser UI: run the e2e job (the CI workflow's options) on this machine; "
                                     "post the PR comment only when asked")
    wu.add_argument("--host", help="bind address, e.g. 0.0.0.0 for other machines (default $TH_WEBUI_HOST, else 127.0.0.1)")
    wu.add_argument("--port", type=int, help="default $TH_WEBUI_PORT, else 8787")
    wu.add_argument("--open", action="store_true", help="open the page in the default browser")
    wu.add_argument("--token", "--password", "-p", dest="token", metavar="TOKEN",
                    help="access token for the page (default: a random one kept in runs/.tmp/webui-token)")
    wu.set_defaults(fn=cmd_webui)

    jb = sp.add_parser("job", help="the web UI's job (the e2e job: trio-test-e2e, the agent, highlights, report) from "
                                   "the command line, with no server (harness/jobrun.py)")
    jbs = jb.add_subparsers(dest="sub", required=True)
    jr = jbs.add_parser("run", help="run one job here and wait for it; exit 0 only when it passed. --target: "
                                     "simulator (default, as in CI; not $TH_TARGET) or rooted-vnc")
    jr.add_argument("-f", "--field", action="append", metavar="NAME=VALUE",
                    help="an input of the e2e job, named as Combined e2e's (.github/workflows/e2e.yml); repeat")
    jr.add_argument("--output", metavar="DIR", help="write steps.json while it runs, and what CI uploads (the run "
                                                    "directory as <app>-e2e-<digits>/, report.html, comment.md) at the end")
    jb.set_defaults(fn=cmd_job)

    fl = sp.add_parser("flow", help="the app's UI flows (harness/flows/trio.py, loop.py)"); fls = fl.add_subparsers(dest="sub", required=True)
    for name in ("onboarding-walk", "add-cgm-sim", "add-pump-sim", "back-home", "dismiss", "settle", "at-home"):
        x = fls.add_parser(name); x.add_argument("--run")
    x = fls.add_parser("add-libre3", help="pair the simulated Libre 3 (`th libre3 start`) in Trio: Add CGM ▸ FreeStyle "
                                          "Libre 3 / 3+, its pairing screens, until the sensor is connected")
    x.add_argument("--run")
    x = fls.add_parser("add-g7", help="pair the simulated Dexcom G7 (`th g7 start`) in Trio: Add CGM ▸ Dexcom G7 / ONE+ / "
                                      "Stelo, its pairing screens, until the app has collected a reading")
    x.add_argument("--run")
    x = fls.add_parser("add-pod", help="pair the simulated pod (`th pod start`) in the app: Add pump ▸ Omnipod, its "
                                       "setup screens, Pair Pod, priming, the cannula, until the pod is running")
    x.add_argument("--run")
    x.add_argument("--mode", choices=["dash", "o5"], help="the pod type to choose (default: the running pod's)")
    x.add_argument("--timeout", type=float, default=360, help="seconds for the whole setup (pairing and priming take about 2 min)")
    tk_help = {"tandem-feature-flags": "open TandemKit's Feature Flags screen and triple-tap the pump image to list them",
               "tandem-feature-flag": "turn one TandemKit feature flag on (or --off), revealing the list first"}
    for name, help_ in tk_help.items():
        x = fls.add_parser(name, help=help_); x.add_argument("--run")
        if name == "tandem-feature-flag":
            x.add_argument("flag", help="its title or rawValue (manualTempBasalSupport, ...: the build's TandemKit "
                                        "lists them in Sources/TandemKit/State/TandemFeatureFlags.swift)")
            x.add_argument("--off", action="store_true", help="turn it off instead")
        where = x.add_mutually_exclusive_group()
        where.add_argument("--here", action="store_true", help="the Feature Flags screen is already showing")
        where.add_argument("--from-pump-settings", action="store_true",
                           help="TandemKit's settings screen is already showing (skips Settings ▸ Devices ▸ Insulin Pump)")
    fl.set_defaults(fn=cmd_flow)

    te = sp.add_parser("test", help="smoke: end-to-end smoke test on the installed build; version-check: run a "
                                    "versionmock scenario file (blacklist / update alerts against mocked builds)")
    te.add_argument("kind", choices=["smoke", "version-check"]); te.add_argument("--name"); te.add_argument("--no-preseed", dest="preseed", action="store_false")
    te.add_argument("--no-devices", dest="devices", action="store_false")
    te.add_argument("--scenarios", metavar="FILE", help="version-check: the scenario file (see harness/scenarios/)")
    te.add_argument("--only", action="append", metavar="NAME", help="version-check: run only this scenario (repeatable)")
    te.add_argument("--settings", action="store_true", help="version-check: also open Settings after each scenario "
                    "and check its \"Known issues\" warning")
    te.add_argument("--timeout", type=float, default=25.0, help="version-check: seconds to wait for an alert (default 25)")
    te.add_argument("--settle", type=float, default=3.0, help="version-check: seconds after each launch before looking")
    te.add_argument("--keep", action="store_true", help="version-check: leave the last scenario's mock set")
    te.add_argument("--part", metavar="I/N", help="version-check: run only the I-th of N parts of the file (a job's "
                    "agent has 5 minutes per command; a scenario with \"reset\": false stays with the one before it)")
    te.add_argument("--run", help="version-check: record into this run (default: $TH_RUN / the current run)")
    te.add_argument("--new-run", action="store_true", help="version-check: record into a new run of its own")
    te.add_argument("--legacy", action="store_true", help="version-check: compare with each scenario's "
                    "expect_legacy (a build from before the change under test) where it has one")
    te.set_defaults(fn=cmd_test)

    vm = sp.add_parser("versionmock", help="make the app report another version / branch / commit and answer its "
                       "version check (blacklist, latest version) from fixtures: a shim loaded at launch, sim and "
                       "rooted-vnc (harness/versionmock.py)")
    vms = vm.add_subparsers(dest="sub", required=True)
    vset = vms.add_parser("set", help="set the mock for the app's next launch (replaces any earlier one)")
    vset.add_argument("--version", help="CFBundleShortVersionString the app reports, e.g. 0.6.0.12")
    vset.add_argument("--dev-version", help="Info.plist AppDevVersion, what Settings shows; a dev build's four-part "
                      "number, e.g. 1.0.2.83 with --version 1.0.2 (default: --version)")
    vset.add_argument("--build-number", help="CFBundleVersion")
    vset.add_argument("--branch", help="BuildDetails.plist com-trio-branch (\"\" = none recorded)")
    vset.add_argument("--sha", help="BuildDetails.plist com-trio-commit-sha (\"\" = none recorded)")
    vset.add_argument("--build-detail", action="append", metavar="KEY=VALUE", help="any BuildDetails.plist key; KEY= removes it")
    vset.add_argument("--info", action="append", metavar="KEY=VALUE", help="any Info.plist key; KEY= removes it")
    vset.add_argument("--blacklist", metavar="FILE", help="serve this file as blacklisted-versions.json (- = stdin)")
    vset.add_argument("--blacklist-entry", action="append", metavar="JSON", help="serve a blacklist of these entries, "
                      "e.g. '{\"version\": \"\", \"sha\": \"a1b2c3d\", \"message\": \"...\"}' (repeatable)")
    vset.add_argument("--blacklist-status", type=int, help="HTTP status for the blacklist (default 200)")
    vset.add_argument("--latest", help="APP_VERSION of main's Config.xcconfig (default: --version, so no update alert)")
    vset.add_argument("--latest-dev", help="APP_DEV_VERSION of dev's Config.xcconfig")
    vset.add_argument("--real-config", action="store_true", help="fetch the real Config.xcconfig even with --version")
    vset.add_argument("--fail", action="append", choices=["blacklist", "config", "dev-config"],
                      help="that request fails as if offline (repeatable)")
    vset.add_argument("--route", nargs=2, action="append", metavar=("URL", "FILE|status:N|offline|timeout"),
                      help="answer another URL (a trailing * matches a prefix)")
    vset.add_argument("--reset-every-launch", action="store_true", help="drop the checker's cache at every launch, "
                      "not only the first after this set")
    vset.add_argument("--relaunch", action="store_true", help="relaunch the app now")
    vcl = vms.add_parser("clear", help="stop mocking (the app keeps it until relaunched)")
    vcl.add_argument("--remove-shim", action="store_true", help="rooted-vnc: also delete the shim from the phone")
    vrs = vms.add_parser("reset", help="drop the version checker's cache and alert stamps again at the next launch")
    vrs.add_argument("--relaunch", action="store_true")
    vlg = vms.add_parser("log", help="what the shim did: what it overrode at launch and each request it answered")
    vlg.add_argument("--json", action="store_true")
    vsh = vms.add_parser("show", help="the mock in force"); vsh.add_argument("--json", action="store_true")
    vms.add_parser("build", help="compile the shim for --target (done on first use)")
    vck = vms.add_parser("check", help="wait for the version alert (or for the blacklist to be served and none to "
                         "come), screenshot it into the run, compare with --expect; exit 1 on a mismatch")
    vck.add_argument("--expect", choices=["update-required", "update-available", "none"])
    vck.add_argument("--message", help="the entry message the Update Required alert must carry")
    vck.add_argument("--no-message", action="store_true", help="the alert must carry only the standard text")
    vck.add_argument("--timeout", type=float, default=25.0); vck.add_argument("--dismiss", action="store_true", help="tap OK after")
    vck.add_argument("--run")
    for x in (vset, vcl, vrs, vlg, vck):
        x.add_argument("--bundle-id", help="default: the last build's")
    vm.set_defaults(fn=cmd_versionmock, bundle_id=None)

    pm = sp.add_parser("permissions", help="simulator: grant the app notification and alarm (AlarmKit) permission, "
                       "which a pre-seeded onboarding never asks for: a shim loaded at one launch asks, the harness "
                       "allows (harness/permissions.py)")
    pms = pm.add_subparsers(dest="sub", required=True)
    pgr = pms.add_parser("grant", help="relaunch the app with the shim, allow its prompts, relaunch it without; exit 1 "
                         "unless every permission asked for was granted")
    pgr.add_argument("--notifications", metavar="OPTS", help="comma-separated: alert,sound,badge,criticalAlert,"
                     "provisional, or none (default alert,sound,badge, what Trio's onboarding asks for)")
    pgr.add_argument("--no-alarmkit", action="store_true", help="do not ask for AlarmKit (iOS 26 alarms)")
    pgr.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for iOS's answers (default 60)")
    pgr.add_argument("--no-relaunch", action="store_true", help="leave the app running with the shim loaded")
    pgr.add_argument("--no-settings", action="store_true",
                     help="when AlarmKit comes back denied without a prompt (the iOS 27 simulator), leave it denied "
                          "instead of switching it on in the Settings app")
    pgr.add_argument("--run", help="record into this run (default: $TH_RUN / the current run)")
    pst = pms.add_parser("status", help="what iOS last answered, as the shim saw it")
    pst.add_argument("--json", action="store_true")
    pcl = pms.add_parser("clear", help="forget the shim's config and status (not the grant)")
    pms.add_parser("build", help="compile the shim (done on first use)")
    for x in (pgr, pst, pcl):
        x.add_argument("--bundle-id", help="default: the last build's")
    pm.set_defaults(fn=cmd_permissions, bundle_id=None)

    wt = sp.add_parser("wait", help=f"wait N seconds in the foreground (1-{WAIT_MAX}), e.g. to let a timeout pass; "
                                    "or --until \"SUBCOMMAND\" --matches REGEX: poll a subcommand until its output "
                                    "matches; how a job's agent waits")
    wt.add_argument("seconds", type=float, nargs="?")
    wt.add_argument("--until", metavar="SUBCOMMAND", help="a harness subcommand to run again and again (no shell; quote "
                                                          "it), e.g. \"logs trio --since 2m\" or \"faketandem status --json --field connection.connected\"")
    wt.add_argument("--matches", metavar="REGEX", help="with --until: wait for an output line matching this (Python regex); it is printed")
    wt.add_argument("--timeout", type=float, help=f"with --until: give up after this many seconds (default and cap {WAIT_MAX}); exit 1")
    wt.add_argument("--every", type=float, default=5.0, help="with --until: seconds between runs (default 5)")
    wt.add_argument("-i", "--ignore-case", action="store_true", help="with --until: --matches ignores case")
    wt.add_argument("--note", help="also record why in the current run")
    wt.set_defaults(fn=cmd_wait)
    return p


def main(argv=None) -> int:
    try:
        argv = hoist_global_options(sys.argv[1:] if argv is None else list(argv))
    except HarnessError as e:
        print(f"th: error: {e}", file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv)
    if args.git_protocol:
        CONFIG.set("TH_GIT_PROTOCOL", args.git_protocol)
    try:
        from . import apps
        apps.select(args.app)
        return args.fn(args) or 0
    except HarnessError as e:
        print(f"th: error: {e}", file=sys.stderr)
        return 2
    except LookupError as e:
        print(f"th: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
