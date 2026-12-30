"""`trio-test-e2e`: one entry point for the whole workflow, usable with flags or interactively.

    ./trio-test-e2e --mode simulator --pr https://github.com/nightscout/Trio/pull/1234
    ./trio-test-e2e --mode vnc --pr https://github.com/jwoglom/TandemKit/pull/395     # submodule PR
    ./trio-test-e2e --app loop --pr https://github.com/jwoglom/TandemKit/pull/395     # the same PR in Loop
    ./trio-test-e2e                                                                    # prompts for everything

`--app loop` (or TH_APP=loop) tests Loop, built from LoopWorkspace, instead of Trio (harness/apps.py): the same stages
with Loop's checkout, scheme and UI flows (harness/flows/loop.py).

Stages (each also available on its own via `./trio-test-harness ...` and as a Claude skill):
  checkout -> build -> install -> launch -> home (+onboarding) -> smoke (fake CGM/pump) -> report -> [PR comment]
A failure up to the launch ends the run (exit 1). One in home or smoke, which only drive the app, is recorded in
run.json's `setup_problems` and the run goes on as `partial` (exit 0), so a job's agent still tests, told what to finish.
The exploratory part — reading the PR description and exercising what it changes — is done by Claude with the
`trio-test-e2e` skill; this script prepares everything, writes runs/<run>/pr.md with the PR description and a test-plan
stub, and can hand off to Claude with --agent.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import CONFIG, REPO_ROOT
from .util import HarnessError, log

PUMPS = ["simulator", "faketandem", "pod-dash", "pod-o5"]
CGMS = ["simulator", "libre3", "g7"]
MODES = {"simulator": "sim", "sim": "sim",
         "rooted-vnc": "rooted-vnc", "vnc": "rooted-vnc", "device": "rooted-vnc",
         "iphone-usb": "iphone-usb", "mirror": "iphone-usb"}


def _tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask(prompt: str, default: str | None = None, choices: list[str] | None = None) -> str:
    if not _tty():
        if default is not None:
            return default
        raise HarnessError(f"missing input ({prompt}) and no terminal to prompt on")
    suffix = f" [{default}]" if default else ""
    if choices:
        suffix = f" ({'/'.join(choices)}){suffix}"
    while True:
        ans = input(f"{prompt}{suffix}: ").strip()
        if not ans and default is not None:
            return default
        if ans and (not choices or ans in choices):
            return ans


def _confirm(prompt: str, default: bool = False) -> bool:
    if not _tty():
        return default
    ans = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not ans else ans in ("y", "yes")


def _app():
    from . import apps
    return apps.current()


def stage_checkout(args) -> tuple[Path, dict]:
    from . import build as B
    log(f"== stage: checkout ({_app().name})")
    src, info = B.prepare_source(branch=args.branch, pr=args.pr, in_place=Path(args.in_place) if args.in_place else None,
                                 submodules=args.submodule, fetch=not args.no_fetch, trio_branch=args.trio_branch,
                                 cherry_picks=args.cherry_pick, submodule_cherry_picks=args.submodule_cherry_pick)
    return src, info


def decide_devices(args, info: dict, src: Path) -> dict:
    """Settle --devices auto: the watch only for Trio on the simulator, and then when the change can reach it."""
    if args.devices != "auto":
        return {"devices": args.devices, "reason": "asked for", "by": "option"}
    if args.target != "sim":
        return {"devices": "phone", "reason": "the watch runs only beside the iPhone simulator", "by": "mode"}
    from . import watchscope
    app = _app()
    d = watchscope.decide(info, src, app.base_branch, app.key)
    log(f"devices: {d['devices']} ({d['by']}: {d['reason']})")
    args.watch = d["devices"] == "phone+watch"
    return d


def decide_rounds(args, info: dict, src: Path) -> dict | None:
    """Settle --pump-scenario: one scenario stays args.pump_scenario; several (named, or picked by `auto`) become
    rounds (harness/rounds.py), round 1 in args.pump_scenario/pump_setup. Returns run.json's `rounds`, or None."""
    from . import rounds as R
    names, by, reason = args.pump_scenarios, "option", ""
    if names == "auto":
        from . import scenarioscope
        app = _app()
        d = scenarioscope.decide(info, src, app.base_branch, app.key)
        names, by, reason = d["scenarios"], d["by"], d["reason"]
        log(f"pump scenarios: {', '.join(names)} ({by}: {reason})")
    if not names:
        args.pump_scenario = None
        return None
    plan = R.plan(names, args.pump_setup, walk_history=by != "option")
    for w in R.preseed_warnings(plan):
        log(f"warning: {w}")
    args.pump_scenario, args.pump_setup = plan[0]["scenario"], plan[0]["setup"]
    if len(plan) == 1:
        return None
    return {"plan": plan, "current": 0, "by": by, "reason": reason, "args": R.saved_args(args)}


def write_pr_notes(run, info: dict) -> Path:
    """runs/<run>/pr.md: PR title + description + what the agent should test. Also printed."""
    app = _app()
    F = app.flows
    lines = [f"# {info.get('pr_title') or info.get('pr') or info.get('branch') or 'in-place build'}", ""]
    lines.append(f"App: {app.name} ({app.default_repo})")
    if info.get("pr_url"):
        lines.append(f"PR: {info['pr_url']}")
    if info.get("pr") and info.get("branch"):
        lines.append(f"PR branch: {info['branch']}" + (f", into {info['base_branch']}" if info.get("base_branch") else ""))
    elif info.get("branch"):
        lines.append(f"Branch: {info['branch']}")
    if info.get("submodule_pr"):
        t = info["submodule_pr"]
        lines.append(f"Submodule PR: {t['slug']}#{t['number']} on submodule `{t['submodule']}` ({app.default_repo} @ {t['trio_branch']})")
    for ov in info.get("submodule_overrides") or []:
        built = (info.get("submodules") or {}).get(ov["name"])
        lines.append(f"Submodule `{ov['name']}`: {ov.get('pr') or ov['ref']}" + (f", built at {built}" if built else ""))
    for c in info.get("cherry_picks") or []:
        lines.append(f"Cherry-picked onto {app.name}: {c['what']}: {c['applied']} commit(s)"
                     + (f", {c['dropped']} already there" if c["dropped"] else ""))
    for c in info.get("submodule_cherry_picks") or []:
        lines.append(f"Cherry-picked onto submodule {c['submodule']}: {c['what']}: {c['applied']} commit(s)"
                     + (f", {c['dropped']} already there" if c["dropped"] else ""))
    lines += [f"Commit: {info.get('sha','?')} {info.get('describe','')}"]
    if d := info.get("devices"):
        lines.append(f"Devices: {d['devices'].replace('+', ' + ')} ({'chosen' if d['by'] == 'option' else d['by'] + ': ' + d['reason']})")
    if pump := info.get("pump"):
        lines.append(f"Pump: {pump}")
    if cgm := info.get("cgm"):
        lines.append(f"CGM: {cgm}")
    if info.get("nightscout"):
        lines.append(f"Nightscout: {info['nightscout']}")
    lines.append("")
    if info.get("pr_body"):
        lines += ["## PR description", "", info["pr_body"].strip(), ""]
    for sp in info.get("submodule_prs") or []:
        lines += [f"## Submodule PR {sp['pr']}: {sp.get('title') or ''}", "", sp.get("url") or "",
                  f"Submodule `{sp['submodule']}`" + (f", PR branch {sp['branch']}" if sp.get("branch") else "")
                  + (f", into {sp['base_branch']}" if sp.get("base_branch") else ""), "",
                  (sp.get("body") or "(no description)").strip(), ""]
    for c in (info.get("cherry_picks") or []) + (info.get("submodule_cherry_picks") or []):
        if pr := c.get("pr"):
            lines += [f"## Cherry-picked PR {pr['pr']}: {pr.get('title') or ''}", "", f"{pr.get('url') or ''}", "",
                      (pr.get("body") or "(no description)").strip(), ""]
    pump, cgm = info.get("pump_device") or F.PUMP_SIMULATOR, info.get("cgm_device") or F.CGM_SIMULATOR
    lines += ["## Test plan (fill in from the description)", "",
              f"1. Smoke: launch, home screen, {cgm} + {pump} (automated by trio-test-e2e).",
              "2. Exercise every user-visible change the description mentions; screenshot before/after each.",
              "3. Note anything that looks wrong with `th run note`.", ""]
    p = run.path / "pr.md"
    p.write_text("\n".join(lines))
    return p


def stage_build(args, src: Path, info: dict):
    from . import build as B
    from . import pod as P
    o5 = P.mode_of(args.pump) == "o5"
    log(f"== stage: build ({_app().name}{', TandemKit on the virtual pump' if args.pump == 'faketandem' else ''}"
        f"{', Omnipod 5 registration data for the simulated pod' if o5 else ''})")
    virtual = B.virtual_pump_build_settings(src) if args.pump == "faketandem" else {}
    # rooted-vnc: unsigned + fake-signed IPA for AppSync; iphone-usb: real automatic signing (TH_DEVELOPER_TEAM) for devicectl
    bi = B.build(src, "sim" if args.target == "sim" else "device", configuration=args.configuration, clean=args.clean,
                 git_info=info, trollstore=(args.target == "rooted-vnc"),
                 conditions=(B.VIRTUAL_PUMP,) if virtual else (), o5_data=o5, **virtual)
    if virtual and B.links_thread_sanitizer(Path(bi.app_path)):
        log(f"WARNING: {bi.app_path} links the ThreadSanitizer runtime; a race it reports can freeze the app")
    return bi


def stage_install(args, bi):
    from .cli import get_driver
    log("== stage: install")
    if args.target == "sim":
        if args.watch:
            # The watch model's own phone + watch pair (harness/watch.py ensure_pair): from here on every command
            # drives that phone.
            from . import watch as WT
            WT.pair(args.watch_model)
        drv = get_driver("sim"); drv.boot()
        if args.watch and args.reinstall:
            get_driver("watch").uninstall(bi.bundle_id)     # before the phone app, whose uninstall would delete it too
        drv.uninstall(bi.bundle_id) if args.reinstall else None
        drv.install(Path(bi.app_path))
        _app().flows.reset_after_install(drv, bi.bundle_id) if args.reinstall else None
        if args.watch:
            # after the phone app: the Watch app installed first was never linked to it
            get_driver("watch").install(Path(bi.app_path))
    elif args.target == "rooted-vnc":
        from . import devices as D
        D.appsync_install(Path(bi.ipa_path), CONFIG.get("TH_DEVICE_UDID") or None)
    else:
        from . import devices as D
        D.xcode_install(Path(bi.app_path))


def stage_launch(args, bi, run):
    """Launch the app with onboarding pre-seeded (or not), and faketandem or the pod, the watch and WebDriverAgent it
    needs. `stage_home` then gets it to its home screen."""
    from .cli import get_driver
    app = _app()
    F = app.flows
    log(f"== stage: launch ({app.name})")
    if args.target == "sim" and args.watch:
        from . import watch as WT
        WT.pair(args.watch_model)
    drv = get_driver(args.target)
    if args.target == "sim":
        drv.boot()
        # a bolus asks for Face ID, which `th faceid match` then answers; without a face it asks for a passcode
        try:
            drv.face_id("enroll")
        except HarnessError as e:
            log(f"Face ID not enrolled: {e}")
        if args.onboarding == "preseed":
            F.preseed_simulator(drv, bi.bundle_id)
        perms = arm_permissions(args, drv, bi)
        from . import cgmsim
        from . import pod as P
        for M in map(cgmsim.module, cgmsim.KINDS):
            if M.KIND != getattr(args, "cgm", None) and M.record():
                # as for a pod below: its record makes every launch inject ImpossiBLE. Before a pod, which needs it gone
                M.stop()
                log(f"stopped the {M.SIM} an earlier run left: this run's CGM is not a {M.NAME}")
        if args.pump == "faketandem":
            stage_faketandem(args, drv, bi, run)
        elif P.mode_of(args.pump):
            stage_pod(args, bi, run)
        elif P.record():
            # its record makes every launch inject ImpossiBLE, which would replace this run's CoreBluetooth too
            P.stop()
            log("stopped the pod an earlier run left: this run's pump is not a pod")
        if emulated_cgm(args):
            stage_cgm(args, run)
        stage_nightscout(args, drv, run)
        if args.nightscout and args.onboarding == "preseed":
            F.preseed_therapy_settings(drv, bi.bundle_id)       # its profile is not uploaded without them
        if args.watch:
            # The Watch app goes first: Trio's phone session checks for it once, when the phone app starts.
            from . import watch as WT
            udid = WT.watch_udid()
            WT.write_settings(udid, wrist=args.watch_wrist, crown=args.watch_crown, text_size=args.watch_text_size)
            WT.start(udid)
            get_driver("watch").launch(bi.bundle_id)
        drv.launch(bi.bundle_id)
        from . import wda as W
        W.start(drv.udid)       # moves it when it runs on another phone (another watch pair)
        if args.watch:
            # the pair's state as the run starts, which `watch link` and the job's `watch evidence` compare with
            # theirs (harness/watchlink.py); never fails the launch
            from . import watchlink
            watchlink.save_snapshot(run, "start")
        if perms:
            answer_permissions(drv, bi, run, perms)
    elif args.target == "rooted-vnc":
        from . import devices as D
        drv.unlock()
        if not F.preseed_phone(bi.bundle_id, onboarding=args.onboarding == "preseed") and args.onboarding == "preseed":
            log(f"{app.name} cannot be pre-seeded on a phone; walking its onboarding instead")
            args.onboarding = "walk"
        D.ssh_kill(app.name)
        D.ssh_launch(bi.bundle_id)
    else:  # iphone-usb: no filesystem access → onboarding must be walked; launch via Spotlight in the mirror
        drv.boot()
        drv.open_app_via_spotlight(app.name)
        if args.onboarding == "preseed":
            log("iphone-usb cannot pre-seed onboarding (no root); walking it instead")
            args.onboarding = "walk"
    time.sleep(6)
    F.step(run, drv, "launch", f"{app.name} launched")
    return drv


def wants_permissions(args) -> bool:
    """--permissions auto grants on the simulator when onboarding is pre-seeded and the app does not ask for its
    permissions after that (Trio: a walked onboarding asks for notification and alarm permission, and the walk allows
    them; a pre-seeded one never does. Loop asks after a pre-seeded onboarding too, and stage_home answers it)."""
    mode = getattr(args, "permissions", "auto")
    if args.target != "sim" or mode == "skip":
        return False
    return mode == "grant" or (args.onboarding == "preseed" and not _app().flows.PROMPTS_AFTER_PRESEED)


def arm_permissions(args, drv, bi) -> dict | None:
    """Before the launch: have it load the shim that asks for notification and alarm permission
    (harness/permissions.py). None when this run does not grant them or the shim cannot be set up."""
    if not wants_permissions(args):
        return None
    from . import permissions as PM
    cfg = PM.config(PM.DEFAULT_NOTIFICATIONS, alarmkit=True)
    try:
        PM.shim_path()
        PM.arm(drv, bi.bundle_id, cfg)
    except HarnessError as e:
        log(f"permissions: not granting notification and alarm permission: {e}")
        PM.disarm(drv, bi.bundle_id)
        return None
    return cfg


def answer_permissions(drv, bi, run, cfg: dict) -> None:
    """After the launch: allow the prompts the shim raised, record what iOS answered, and launch without it from now."""
    from . import permissions as PM
    F = _app().flows
    try:
        st = PM.answer_prompts(drv, bi.bundle_id, cfg, F, run)
    finally:
        PM.disarm(drv, bi.bundle_id)
    if PM.needs_settings(st, cfg):
        # the iOS 27 simulator denies AlarmKit without its prompt; its switch in Settings still works
        log(f"permissions: {PM.describe(st)}; switching AlarmKit on in Settings")
        try:
            st = PM.merge_settings(st, PM.grant_in_settings(drv, bi.bundle_id, F, run, app_name=_app().name))
        except HarnessError as e:
            log(f"permissions: Settings did not switch AlarmKit on: {e}")
            drv.launch(bi.bundle_id)
            PM._new_wda_session(drv)
    note = PM.describe(st)
    log(f"permissions: {note}")
    run.update_meta(permissions=st)
    F.step(run, drv, "permissions", ("Granted: " if PM.granted(st, cfg) else "NOT granted: ") + note)


def stage_home(args, drv, run) -> None:
    """Clear what the launched app shows first (its onboarding, when walked) and confirm the home screen."""
    app = _app()
    F = app.flows
    F.settle(drv, run)
    if (args.onboarding == "walk" or F.PROMPTS_AFTER_PRESEED) and not F.at_home(drv):
        F.walk_onboarding(drv, run)
    F.settle(drv, run)
    if not F.at_home(drv):
        F.step(run, drv, "not-home", "Home screen not detected after launch")
        raise HarnessError(f"{app.name} did not reach the home screen; see the run screenshots")
    F.step(run, drv, "home", "Home screen")
    if getattr(args, "watch", False):
        from .cli import get_driver
        F.step(run, get_driver("watch"), "watch-home", "Watch app on the paired watch simulator")


def setup_problem(run, drv, problems: list[dict], what: str, e: BaseException) -> None:
    """Records a setup step that failed once the app was running: a job's agent can finish it, so the run goes on."""
    log(f"SETUP INCOMPLETE: {what}: {type(e).__name__}: {e}")
    problems.append({"what": what, "error": f"{type(e).__name__}: {e}"})
    run.update_meta(setup_problems=problems)
    try:
        _app().flows.step(run, drv, "setup-incomplete", f"{what} did not finish: {type(e).__name__}: {e}")
    except Exception as shot:  # noqa: BLE001 - the screenshot is a courtesy; the problem is already recorded
        log(f"no screenshot of the setup problem: {shot}")


def pr_context(run_dir) -> str:
    """pr.md for the agent's prompt: what is under test (title, links, branches, the commits built, every PR's
    description), so the agent starts with it instead of reading the file first. Empty without one."""
    try:
        text = (Path(run_dir) / "pr.md").read_text()
    except OSError:
        return ""
    text = text.split("\n## Test plan", 1)[0].strip()
    return f"\n## The change under test (also in `{run_dir}/pr.md`)\n\n{text}\n" if text else ""


def setup_notes(run_dir) -> str:
    """ci/agent-setup-incomplete.md with what run_dir's setup left undone; empty when it finished."""
    try:
        problems = json.loads((Path(run_dir) / "run.json").read_text()).get("setup_problems") or []
    except (OSError, ValueError):
        return ""
    if not problems:
        return ""
    lines = "\n".join(f"- {p['what']}: {p['error']}" for p in problems)
    return (REPO_ROOT / "ci" / "agent-setup-incomplete.md").read_text().replace("{problems}", lines)


def stage_faketandem(args, drv, bi, run) -> dict:
    """faketandem for the app to pair with, or already paired with, before the app launches: the launch hands the app
    its address (harness/faketandem.py)."""
    from . import faketandem as FT
    F = _app().flows
    log(f"== stage: faketandem ({args.pump_setup}{', scenario ' + args.pump_scenario if args.pump_scenario else ''})")
    if not bi.virtual_pump:
        raise HarnessError(f"the {_app().name} build at {bi.app_path} is not a virtual-pump build; build it with "
                           "--pump faketandem")
    state = FT.start(setup=args.pump_setup, scenario=args.pump_scenario, ref=args.faketandem_ref,
                     reuse=getattr(args, "faketandem_reuse", None))
    seeded = F.preseed_virtual_pump(drv, bi.bundle_id,
                                    FT.paired_pump_manager_state(state) if args.pump_setup == "preseed" else None,
                                    onboarding=args.onboarding == "preseed")
    lines = FT.summary()
    run.update_meta(pump={"kind": "faketandem", "setup": args.pump_setup, "scenario": args.pump_scenario or "",
                          "faketandem": {k: state.get(k) for k in ("sha", "ref", "source")},
                          "pairing_code": state["pairing_code"], "at_start": lines})
    run.log_step("faketandem", f"faketandem {state.get('sha') or ''} started ({args.pump_setup}"
                 + (f", scenario {args.pump_scenario}" if args.pump_scenario else "") + "): " + "; ".join(lines))
    log(f"seeded {[str(p) for p in seeded]}")
    return state


def stage_pod(args, bi, run) -> dict:
    """The simulated pod for the app to pair, before the app launches: the launch injects ImpossiBLE, with which the
    app's OmnipodKit talks to the pod instead of mocking one (harness/pod.py)."""
    from . import pod as P
    mode = P.mode_of(args.pump)
    log(f"== stage: pod ({P.MODES[mode]}, "
        + ("paired by the smoke stage" if pairs_pod(args) else "left to be paired in the app") + ")")
    if mode == "o5" and not bi.pod_o5:
        raise HarnessError(f"the {_app().name} build at {bi.app_path} has no Omnipod 5 registration data, without which "
                           "OmnipodKit will not begin an Omnipod 5 pairing; build it with --pump pod-o5")
    state = P.start(mode=mode, ref=getattr(args, "pod_ref", None), reuse=getattr(args, "pod_prepared", None))
    lines = P.summary()
    run.update_meta(pump={"kind": "pod", "mode": mode, "setup": args.pump_setup, "paired": False,
                          "pod": {k: state.get(k) for k in ("sha", "ref", "source")}, "at_start": lines})
    run.log_step("pod", f"pod {state.get('sha') or ''} started ({P.MODES[mode]}): " + "; ".join(lines))
    return state


def emulated_cgm(args):
    """The module of the run's emulated sensor (harness/libre3.py, harness/g7.py), None with the app's simulated CGM."""
    from . import cgmsim
    return cgmsim.module(getattr(args, "cgm", None))      # a round saved before --cgm has none


def stage_cgm(args, run) -> dict:
    """The emulated sensor, before the app launches: the launch connects the app to it (harness/cgmsim.py). The smoke
    stage pairs it."""
    M = emulated_cgm(args)
    log(f"== stage: {M.KIND} (a simulated {M.NAME})")
    state = M.start(reuse=getattr(args, "cgm_prepared", None) or M.record())
    lines = M.summary()
    run.update_meta(cgm={"kind": M.KIND, "paired": False,
                         M.SIM: {k: state.get(k) for k in ("sha", "ref", "source")}, "at_start": lines})
    run.log_step(M.KIND, f"{M.SIM} {state.get('sha') or ''} started: " + "; ".join(lines))
    return state


def pair_cgm(args, drv, run) -> None:
    M = emulated_cgm(args)
    lines = M.summary(getattr(_app().flows, f"add_{M.KIND}")(drv, run))
    run.update_meta(cgm={**(run.meta.get("cgm") or {}), "paired": True, "after_setup": lines})
    run.log_step(f"{M.KIND}-paired", f"{M.NAME} paired and connected: " + "; ".join(lines))


def cgm_name(args) -> str:
    M = emulated_cgm(args)
    return f"{M.NAME} ({M.SIM})" if M else _app().flows.CGM_SIMULATOR


def stage_nightscout(args, drv, run) -> None:
    """--nightscout: a new, empty Nightscout, and its CA trusted in this simulator, before the app launches
    (harness/nightscout.py). A run without it stops one an earlier run left."""
    from . import nightscout as NS
    if not getattr(args, "nightscout", False):
        if NS.record():
            NS.stop()
            log("stopped the Nightscout an earlier run left: this run has none")
        return
    log("== stage: nightscout")
    state = NS.start(getattr(args, "nightscout_prepared", None))
    NS.trust(drv)
    run.update_meta(nightscout={"version": state["version"], "url": state["url"], "connected": False})
    run.log_step("nightscout", f"Nightscout {state['version']} started at {state['url']}, empty")


def connects_nightscout(args) -> bool:
    """Whether the smoke stage connects the app to Nightscout (harness/flows/nightscout.py)."""
    return bool(getattr(args, "nightscout", False)) and not args.no_smoke


def connect_nightscout(args, drv, run, problems: list[dict]) -> None:
    """Connects the app to Nightscout through its own settings; a failure is recorded, for a job's agent to finish."""
    from .flows import nightscout as NF
    try:
        NF.connect(drv, run)
    except Exception as e:  # noqa: BLE001
        setup_problem(run, drv, problems, "connecting Trio to Nightscout (`th nightscout connect` tries again)", e)
        return
    run.update_meta(nightscout={**(run.meta.get("nightscout") or {}), "connected": True})


def pairs_pod(args) -> bool:
    """Whether the smoke stage pairs the pod itself: a pod pump with --pump-setup preseed. Nothing can be seeded for a
    pod (pairing is a key exchange with it), so "preseed" drives the app's own setup (harness/flows/omnipod.py)."""
    from . import pod as P
    return bool(P.mode_of(args.pump)) and args.pump_setup == "preseed" and not args.no_smoke


def smoke_devices(args) -> list[str]:
    """What the smoke stage sets up: the app's simulated CGM and/or pump (Trio: Glucose Simulator, Loop: CGM Simulator;
    both: Pump Simulator). With the faketandem pump or a pod, the CGM only: the Tandem pump is pre-paired or left to be
    set up, and the pod is paired after the CGM (`pairs_pod`) or left too. With --cgm libre3 or g7 the CGM is that
    sensor."""
    if args.no_smoke:
        return []
    F = _app().flows
    return [n for n, off in ((cgm_name(args), args.no_cgm_sim),
                             (F.PUMP_SIMULATOR, args.no_pump_sim or args.pump != "simulator")) if not off]


def pair_pod(args, drv, run, problems: list[dict]) -> str:
    """Pairs, primes and starts the pod through the app's own setup; returns the note for the smoke stage's last step.
    A setup that fails is recorded and left on the screen it stopped at, where a job's agent can take it on."""
    from . import pod as P
    from .flows import omnipod as OP
    F = _app().flows
    name = P.MODES[P.mode_of(args.pump)]
    try:
        status = OP.add_pod(drv, run, F, P.mode_of(args.pump))
    except Exception as e:  # noqa: BLE001
        setup_problem(run, drv, problems, f"pairing the {name} pod", e)
        return f", but the {name} pod (pod emulator) is not set up"
    lines = P.summary(status)
    run.update_meta(pump={**(run.meta.get("pump") or {}), "paired": True, "after_setup": lines})
    run.log_step("pod-paired", f"{name} pod paired, primed and running: " + "; ".join(lines))
    return f" + the {name} pod (pod emulator), paired and running"


def _pump_connected(timeout: float = 120) -> bool:
    """Whether the pre-seeded driver has connected to faketandem and authenticated."""
    from . import faketandem as FT
    deadline = time.time() + timeout
    while time.time() < deadline:
        auth = FT.api("GET", "/api/state").get("auth") or {}
        if auth.get("authenticated"):
            return True
        time.sleep(3)
    return False


def stage_smoke(args, drv, run, bi=None, problems: list[dict] | None = None):
    """Adds the simulated devices. Each one that fails is recorded (`setup_problem`) and the others still go on."""
    app = _app()
    F = app.flows
    problems = [] if problems is None else problems
    want = smoke_devices(args)
    log(f"== stage: smoke ({' + '.join(want + (['the pod'] if pairs_pod(args) else []) + (['Nightscout'] if connects_nightscout(args) else []))})")
    F.settle(drv, run)
    if F.devices_configured(drv):
        if M := emulated_cgm(args):
            raise HarnessError(f"the app still has the devices of an earlier install, and this run's {M.NAME} is a new "
                               "sensor it does not know: run with --reinstall")
        run.log_step("devices-present", "CGM and pump already configured from a previous install (app data kept); skipping setup")
        F.step(run, drv, "home-with-devices", "Home with devices already configured")
        if connects_nightscout(args):
            connect_nightscout(args, drv, run, problems)
        _watch_with_data(args, run)
        return

    def add_cgm():
        if emulated_cgm(args):
            return pair_cgm(args, drv, run)
        F.add_cgm_simulator(drv, run)
        time.sleep(1.5)
        if args.target == "sim" and bi and F.give_cgm_glucose(drv, bi.bundle_id):
            run.log_step("cgm-glucose", f"gave the {F.CGM_SIMULATOR} a sine-curve glucose model and relaunched {app.name}")
            time.sleep(6)
            F.settle(drv, run)

    for name, add, shortcut in ((cgm_name(args), add_cgm, F.ADD_CGM),
                                (F.PUMP_SIMULATOR, lambda: F.add_pump_simulator(drv, run), F.ADD_PUMP)):
        if name not in want:
            continue
        try:
            if F.offers(drv, shortcut):
                add()
            elif add is add_cgm and emulated_cgm(args):
                raise HarnessError("the app already has a CGM from an earlier install; run with --reinstall")
        except Exception as e:  # noqa: BLE001
            setup_problem(run, drv, problems, f"adding the {name}", e)
            try:
                if add is add_cgm and getattr(args, "cgm", None) == "g7" and bi:
                    drv.launch(bi.bundle_id)        # G7SensorKit's setup stays in front, over the way to the pump
                    time.sleep(5)
                F.back_to_home(drv)
            except Exception as back:  # noqa: BLE001
                log(f"could not get back to the home screen: {back}")
    pump_note = ""
    if args.pump == "faketandem" and args.pump_setup == "preseed":
        connected = _pump_connected()
        pump_note = (" + the pre-paired Tandem pump (faketandem)" if connected
                     else ", but the pre-paired Tandem pump did not connect to faketandem in 2 minutes")
        run.log_step("pump-connected" if connected else "pump-not-connected", pump_note.lstrip(" +,"))
        if not connected:
            run.log_step("note", "The pre-seeded TandemKit driver never authenticated with faketandem: see "
                                 "`th faketandem status` and `th logs tandem`")
    elif args.pump == "faketandem":
        pump_note = "; the Tandem pump (faketandem) is left for the setup walk"
    elif pairs_pod(args):
        pump_note = pair_pod(args, drv, run, problems)
    elif args.pump != "simulator":
        pump_note = "; the pod (pod emulator) is left for the setup walk"
    if connects_nightscout(args):
        connect_nightscout(args, drv, run, problems)
    time.sleep(4)
    F.settle(drv, run)
    F.step(run, drv, "home-with-devices", f"Home with {' + '.join(want)}{pump_note}")
    _watch_with_data(args, run)


def _watch_with_data(args, run) -> None:
    if not getattr(args, "watch", False):
        return
    from .cli import get_driver
    F = _app().flows
    w = get_driver("watch")
    # the phone pushes its state to the watch on its next loop; until then the Watch app says it has none
    no_data = getattr(F, "WATCH_NO_DATA", None)
    for _ in range(12):
        if not no_data or not w.find(no_data):
            break
        time.sleep(5)
    F.step(run, w, "watch-with-data", "Watch app after the phone's fake CGM and pump are set up")


def stage_report(args, run) -> Path | None:
    """The run's report.html, best effort: the agent and the workflow's later steps render it again."""
    from .report import render_html
    log("== stage: report")
    collect_crashes(args, run)
    try:
        return render_html(run)
    except Exception as e:  # noqa: BLE001 - a report that fails to render must not keep the agent from running
        log(f"report.html did not render: {type(e).__name__}: {e}")
        return None


def collect_crashes(args, run) -> None:
    """The app's crash reports since the run started go into the run's crashes/, one step each (best effort)."""
    from . import appdebug, apps
    from .build import BuildInfo
    from .cli import norm_target
    target = norm_target(args.mode)
    if target not in ("sim", "rooted-vnc"):
        return
    app = apps.current()
    try:
        if target == "sim":
            from . import appdb
            from .cli import get_driver
            bundle = appdb.installed_bundle(get_driver("sim"), app)
        else:
            bi = BuildInfo.load(app)
            bundle = bi.bundle_id if bi else app.bundle_id(CONFIG.team_for("device"))
        for r in appdebug.save_crashes(run, target, app.name, bundle):
            log(f"{app.name} crashed during the run: {run.path / 'crashes' / r['name']}")
    except Exception as e:  # noqa: BLE001 - the report must still render
        log(f"crash reports not collected: {e}")


def stage_comment(args, run, pr_url: str | None) -> None:
    from .report import post_to_pr
    if not pr_url:
        return
    if args.comment == "never":
        return
    if args.comment == "ask" and not _confirm(f"Post a comment with the report on {pr_url}?", default=False):
        return
    print(post_to_pr(run, pr_url, mode="comment", artifact_url=args.artifact_url))


def hand_off_to_agent(run, pr_url: str | None, mode: str, *, watch: bool = False, pump: str = "simulator",
                      cgm: str = "simulator", nightscout: bool = False) -> None:
    claude = shutil.which("claude")
    if not claude:
        raise HarnessError("claude CLI not found on PATH")
    app = _app()
    from . import cgmsim
    M = cgmsim.module(cgm)
    prompt = (f"Use the trio-test-e2e skill. A {app.name} run has already been prepared by `trio-test-e2e` (--app {app.key}; "
              f"TH_APP={app.key} is set, so every ./trio-test-harness command acts on {app.name}): run dir {run.path} "
              f"(mode {mode}{', PR ' + pr_url if pr_url else ''}). The app is installed, launched, on the home screen with "
              f"fake CGM/pump configured. Read {run.path}/pr.md, exercise what the PR description says with `./trio-test-harness` commands, "
              f"screenshot each step into this run, finish the run, publish report.html as an Artifact, and ask me whether "
              f"to post the PR comment (./trio-test-harness report pr --artifact-url ...)."
              + (" A paired watch simulator runs the Watch app with the input agent up: drive it with "
                 "`./trio-test-harness --target watch shot|tap-text|find|tree|crown` (trio-ui-drive skill, Watch section)."
                 if watch else "")
              + (" The pump is a Tandem Mobi emulated by faketandem (trio-fake-devices skill, faketandem section): "
                 "`./trio-test-harness faketandem status` says what it holds; pr.md says whether it is pre-paired or "
                 "left for you to set up in the app." if pump == "faketandem" else "")
              + (" The pump is an Omnipod emulated by pod (trio-fake-devices skill, pod section): "
                 "`./trio-test-harness pod status` says what it holds; pr.md says whether trio-test-e2e paired it or "
                 "left it for you to pair in the app. Always start the app with `./trio-test-harness launch`: a tap "
                 "on its icon starts it without ImpossiBLE, and it then mocks the pod." if pump.startswith("pod-") else "")
              + (f" The CGM is a {M.NAME} emulated by {M.SIM} (trio-fake-devices skill, {M.KIND} section): "
                 f"`./trio-test-harness {M.KIND} status` says what it reports. Always start the app with "
                 "`./trio-test-harness launch`: started from its icon it cannot reach the sensor." if M else "")
              + (" A Nightscout runs beside the simulator and Trio uploads to it (trio-fake-devices skill, Nightscout "
                 "section): `./trio-test-harness nightscout status` says what it holds." if nightscout else ""))
    from . import rounds as R
    prompt += R.agent_notes(run.path, job=False)
    os.execv(claude, [claude, prompt])


def run_stages(args):
    """checkout -> build -> install -> launch -> smoke -> report. Returns (exit code, run, PR URL, pr.md)."""
    from .report import Run
    from .build import BuildInfo
    src, info = stage_checkout(args)
    pr_url = info.get("pr_url")
    # a branch with a cherry-picked PR on top is a test of that PR (its title, its comment)
    picked = next((c["pr"] for c in (info.get("cherry_picks") or []) + (info.get("submodule_cherry_picks") or [])
                   if c.get("pr")), None)
    if picked and not info.get("pr"):
        pr_url = pr_url or picked.get("url")
        info.setdefault("pr_title", f"{picked.get('title')} (on {info.get('branch')})")
    if args.checkout_only:
        print(json.dumps(info, indent=2, default=str)); return 0, None, None, None
    info["devices"] = decide_devices(args, info, src)
    rounds_meta = decide_rounds(args, info, src) if args.pump == "faketandem" else None
    from . import pod as P
    if P.mode_of(args.pump):
        # before the build: an OmnipodKit that always mocks the pod in the Simulator would never reach this one
        P.check_source(src, _app().name)
        kind = P.MODES[P.mode_of(args.pump)]
        info["pump_device"] = f"the {kind} pod on the pod emulator"
        info["pump"] = f"{kind} on the pod emulator, " + ("paired through the app's setup by trio-test-e2e"
                                                          if pairs_pod(args) else "to be paired in the app")
        # the pod and ImpossiBLE's library are built now: neither waits for the app's build to say it cannot be
        args.pod_prepared = P.prepare(args.pod_ref)
    if M := emulated_cgm(args):
        # both before the build, as for a pod
        M.check_source(src, _app().name)
        info["cgm_device"] = f"the {M.NAME} on {M.SIM}"
        info["cgm"] = f"{M.NAME} on {M.SIM}, a simulated sensor {M.CADENCE}, " + (
            "paired through the app's own screens by trio-test-e2e" if cgm_name(args) in smoke_devices(args)
            else "to be paired in the app")
        args.cgm_prepared = M.prepare()
    if args.pump == "faketandem":
        info["pump_device"] = "the Tandem pump on faketandem"
        info["pump"] = (f"Tandem on faketandem, {'pre-paired' if args.pump_setup == 'preseed' else 'to be set up in the app'}"
                        + (f", scenario {args.pump_scenario}" if args.pump_scenario and not rounds_meta else ""))
        if rounds_meta:
            info["pump"] += (f"; {len(rounds_meta['plan'])} scenarios, one after another from a new pump and a "
                             "reinstalled app: " + ", ".join(f"{r['scenario']} ({r['setup']})" for r in rounds_meta["plan"])
                             + (f" (chosen by {rounds_meta['by']}: {rounds_meta['reason']})" if rounds_meta.get("reason") else ""))
    if args.nightscout:
        from . import nightscout as NS
        # built now for the same reason: it needs Node.js and a download
        args.nightscout_prepared = NS.prepare()
        info["nightscout"] = (f"Nightscout {args.nightscout_prepared['version']} beside the simulator, "
                              + ("left to be connected in the app" if args.no_smoke else "connected by trio-test-e2e"))
    name = (f"pr-{info['pr'].split('#')[-1]}" if info.get("pr") else (info.get("branch") or "inplace")).replace("/", "-")
    if info.get("cherry_picks") or info.get("submodule_cherry_picks"):
        name += "-picks"
    app = _app()
    if app.key != "trio":
        name = f"{app.key}-{name}"
    if args.pump != "simulator":
        name += f"-{args.pump}"
    if emulated_cgm(args):
        name += f"-{args.cgm}"
    if args.nightscout:
        name += "-nightscout"
    run = Run.new(f"{name}-{args.target}", {"target": args.target, "mode": args.mode, "app": app.key, "watch": args.watch,
                                             "devices": info.get("devices"),
                                             "title": f"{app.name} test: {info.get('pr_title') or info.get('branch') or 'in-place'} ({args.mode})",
                                             "pr_url": pr_url})
    if rounds_meta:
        from . import rounds as R
        run.update_meta(rounds=rounds_meta)
        R.log_round(run, rounds_meta)
    notes = write_pr_notes(run, info)
    print(f"\n--- {notes} ---\n" + notes.read_text() + "\n---\n")
    # Up to a running app, a failure ends the run: nothing can be tested without it. After that, what fails is driving
    # the app (reaching its home screen, adding the simulated devices), which a job's agent can finish itself, so it is
    # recorded (`setup_problem`, `setup_notes`) and the run goes on to the agent.
    try:
        bi = BuildInfo.load() if args.skip_build else stage_build(args, src, info)
        if bi is None:
            raise HarnessError(f"--skip-build: no earlier {app.name} build ({app.last_build.name})")
        run.update_meta(build=bi.__dict__)
        if not args.skip_install:
            stage_install(args, bi)
        drv = stage_launch(args, bi, run)
    except Exception as e:  # noqa: BLE001
        run.finish("failed", f"{type(e).__name__}: {e}")
        stage_report(args, run)
        log(f"FAILED: {e}")
        print(f"run: {run.path}")
        return 1, run, pr_url, notes
    problems: list[dict] = []
    try:
        stage_home(args, drv, run)
    except Exception as e:  # noqa: BLE001
        setup_problem(run, drv, problems, f"reaching {app.name}'s home screen", e)
    if smoke_devices(args) or pairs_pod(args) or connects_nightscout(args):
        first = len(run.steps())
        try:
            stage_smoke(args, drv, run, bi, problems)
        except Exception as e:  # noqa: BLE001
            setup_problem(run, drv, problems, "the smoke stage", e)
        if args.hide_setup_screenshots:
            # Only the fake CGM/pump setup is hidden; launch, home and everything after stay in the report.
            run.update_meta(hidden_steps=[first, len(run.steps())])
    want = smoke_devices(args)
    if args.pump == "faketandem" and args.pump_setup == "preseed" and want:
        want.append("Tandem pump (faketandem)")
    if (run.meta.get("pump") or {}).get("paired"):
        want.append(f"{P.MODES[P.mode_of(args.pump)]} pod (pod emulator)")
    if (run.meta.get("nightscout") or {}).get("connected"):
        want.append("Nightscout")
    if problems:
        run.finish("partial", f"{app.name} launched, but its setup did not finish: "
                   + "; ".join(f"{p['what']}: {p['error']}" for p in problems))
    else:
        run.finish("passed", f"{app.name} launched, reached the home screen"
                   + (f", {' + '.join(want)} configured" if want else "") + ".")
    html = stage_report(args, run)
    print(f"\nrun:    {run.path}\nreport: {html}\npr.md:  {notes}")
    return 0, run, pr_url, notes


def main(argv=None) -> int:
    from . import apps
    from .faketandem import SCENARIOS
    from .jobguard import refuse_inside_job_agent
    refuse_inside_job_agent("trio-test-e2e")
    p = argparse.ArgumentParser(prog="trio-test-e2e", description="End-to-end Trio or Loop test: checkout → build → install → smoke → report")
    p.add_argument("--app", choices=sorted(apps.APPS),
                   help="the app under test: trio (nightscout/Trio) or loop (LoopKit/LoopWorkspace); default $TH_APP, else trio")
    p.add_argument("--mode", choices=sorted(MODES),
                   help="simulator | rooted-vnc (jailbroken iPhone: TrollVNC + SSH + AppSync) | iphone-usb (any iPhone via "
                        "macOS iPhone Mirroring; needs a signed build + devicectl)")
    p.add_argument("--pr", help="a PR on the app's repo or one of its submodules (URL, owner/repo#N); Loop's own repo "
                                "(LoopKit/Loop) is a LoopWorkspace submodule")
    p.add_argument("--branch", help="branch of the app's repo instead of a PR: feat/x (origin, else upstream), "
                                    "upstream:feat/x, owner/repo:feat/x")
    p.add_argument("--trio-branch", help="branch of the app's repo (Trio, LoopWorkspace) to test a submodule PR against "
                                         "(default: derived from .gitmodules)")
    from .build import CHERRY_PICK_HELP, SUBMODULE_CHERRY_PICK_HELP
    p.add_argument("--cherry-pick", action="append", metavar="SPEC", help=CHERRY_PICK_HELP)
    p.add_argument("--submodule-cherry-pick", action="append", metavar="SPEC", help=SUBMODULE_CHERRY_PICK_HELP)
    p.add_argument("--submodule", action="append", default=[], help="extra NAME@REF overrides")
    p.add_argument("--in-place", help="build this checkout as-is")
    p.add_argument("--configuration", default="Debug")
    p.add_argument("--clean", action="store_true"); p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--reinstall", action="store_true", default=True)
    p.add_argument("--onboarding", choices=["preseed", "walk"], default="preseed")
    p.add_argument("--permissions", choices=["auto", "grant", "skip"], default="auto",
                   help="simulator: grant the app notification and alarm (AlarmKit) permission at launch, allowing "
                        "the iOS prompts (harness/permissions.py); auto = when onboarding is pre-seeded, which never "
                        "asks for them")
    p.add_argument("--devices", choices=["phone", "phone+watch", "auto"], default="phone",
                   help="phone (default): the iPhone app only. phone+watch: also a watch simulator paired with the "
                        "phone, the app's Watch app on it and the watch input agent, for `th --target watch ...` "
                        "(simulator; Trio or Loop). auto: a small model decides from every PR of the run (the app's and its "
                        "submodules': titles, descriptions, changed files; harness/watchscope.py)")
    p.add_argument("--watch", dest="devices", action="store_const", const="phone+watch", help="= --devices phone+watch")
    p.add_argument("--watch-model", metavar="MODEL", help="watch size: 40mm, 41mm, 42mm, 44mm, 45mm, 46mm, 49mm (or "
                                                          "ultra), or a model name from `th watch model` (default "
                                                          "TH_WATCH_SIM_DEVICE)")
    p.add_argument("--watch-wrist", choices=["left", "right"])
    p.add_argument("--watch-crown", choices=["left", "right"], help="the side the Digital Crown is on")
    p.add_argument("--watch-text-size", metavar="SIZE", help="watch text size (`th watch settings --help`)")
    p.add_argument("--cgm", choices=CGMS, default="simulator",
                   help="the CGM the run sets up: simulator (default, the app's built-in one), libre3 (a FreeStyle Libre 3 "
                        "emulated by LoopKit/libre3sim, harness/libre3.py) or g7 (a Dexcom G7 emulated by LoopKit/g7sim, "
                        "harness/g7.py). Trio pairs and reads either with its own driver, through ImpossiBLE injected at "
                        "launch (Trio, simulator, not with a pod)")
    p.add_argument("--pump", choices=PUMPS, default="simulator",
                   help="simulator (default): the app's Pump Simulator. faketandem: a Tandem Mobi emulated by faketandem, "
                        "with TandemKit built on its virtual pump (simulator, Debug; harness/faketandem.py). pod-dash, "
                        "pod-o5: an Omnipod DASH or Omnipod 5 emulated by LoopKit/pod, which the app's OmnipodKit "
                        "reaches through ImpossiBLE, injected at launch (simulator; harness/pod.py)")
    p.add_argument("--pump-setup", choices=["preseed", "walk"], default="preseed",
                   help="with --pump faketandem: preseed (default) starts the app with the pump already paired; walk "
                        "leaves it to be added and paired in the app (the agent walks TandemKit's setup). With a pod: "
                        "preseed has the smoke stage pair, prime and start the pod through the app's own setup "
                        "(nothing can be seeded: pairing is a key exchange with the pod); walk leaves the pod unpaired")
    p.add_argument("--pump-scenario", metavar="NAME[,NAME...]|auto",
                   help="with --pump faketandem: hours of pump use replayed before the app connects (faketandem "
                        "-scenario): a preset (" + ", ".join(SCENARIOS) + ") or a scenario JSON file. Several, "
                        "comma-separated, run one after another in this run, each from a new pump and a reinstalled "
                        "app (harness/rounds.py); auto lets a small model pick up to 4 from the run's PRs, set up in "
                        "the app (walk) for the ones that test history dating")
    p.add_argument("--faketandem-ref", metavar="REF",
                   help="faketandem branch, tag or sha to build (default $TH_FAKETANDEM_REF, else main)")
    p.add_argument("--pod-ref", metavar="REF",
                   help="with a pod pump: the branch or tag of LoopKit/pod to build (default $TH_POD_REF, else main)")
    p.add_argument("--nightscout", action="store_true",
                   help="run a real Nightscout beside the simulator, with an empty database, and connect Trio to it, "
                        "uploads on (simulator, Trio; needs Node.js 20 or newer; harness/nightscout.py)")
    p.add_argument("--skip-build", action="store_true", help="reuse build/last-build.json")
    p.add_argument("--skip-install", action="store_true")
    p.add_argument("--no-smoke", action="store_true", help="stop after reaching the home screen")
    p.add_argument("--no-cgm-sim", action="store_true", help="smoke: do not add the Glucose Simulator (Loop: CGM Simulator)")
    p.add_argument("--no-pump-sim", action="store_true", help="smoke: do not add the Pump Simulator")
    p.add_argument("--hide-setup-screenshots", action="store_true",
                   help="leave the fake CGM/pump setup steps out of report.html and the PR comment once they "
                        "succeeded (kept in the run directory)")
    p.add_argument("--checkout-only", action="store_true")
    p.add_argument("--comment", choices=["ask", "auto", "never"], default="ask")
    p.add_argument("--artifact-url", help="claude.ai artifact link to include in the PR comment")
    p.add_argument("--agent", dest="agent", action="store_true", default=None,
                   help="after the smoke test, open Claude Code with the trio-test-e2e skill (default when run from a terminal "
                        "outside Claude Code and `claude` is installed)")
    p.add_argument("--no-agent", dest="agent", action="store_false")
    p.add_argument("--yes", "-y", action="store_true", help="no prompts; defaults everywhere")
    p.add_argument("--git-protocol", choices=["ssh", "https"],
                   help="how git reaches GitHub: ssh (key in ssh-agent) or https (gh CLI login); default $TH_GIT_PROTOCOL or ssh")
    args = p.parse_args(argv)
    app = apps.select(args.app)
    if args.git_protocol:
        CONFIG.set("TH_GIT_PROTOCOL", args.git_protocol)

    if not args.mode:
        args.mode = "simulator" if args.yes else _ask("Target", default="simulator", choices=["simulator", "rooted-vnc", "iphone-usb"])
    args.target = MODES[args.mode]
    if args.devices == "phone+watch" and args.target != "sim":
        raise HarnessError("--devices phone+watch needs --mode simulator: the watch is a simulator paired with the "
                           "iPhone simulator")
    args.watch = args.devices == "phone+watch"     # auto is settled after the checkout (run_stages)
    if args.pump == "faketandem" and (args.target != "sim" or args.configuration != "Debug"):
        raise HarnessError("--pump faketandem needs --mode simulator and a Debug build: TandemKit's virtual pump replaces "
                           "CoreBluetooth only in a Debug build, and faketandem is reached over the Mac's loopback")
    from . import pod as POD
    if POD.mode_of(args.pump) and args.target != "sim":
        raise HarnessError(f"--pump {args.pump} needs --mode simulator: the pod is served to the app through "
                           "ImpossiBLE, which replaces CoreBluetooth in the iOS Simulator only")
    if M := emulated_cgm(args):
        if args.target != "sim":
            raise HarnessError(f"--cgm {args.cgm} needs --mode simulator: the sensor is served to the app through ImpossiBLE, "
                               "which replaces CoreBluetooth in the iOS Simulator only")
        if app.key != "trio":
            raise HarnessError(f"--cgm {args.cgm} is for Trio: {M.NOT_LOOP}")
        if POD.mode_of(args.pump):
            raise HarnessError(f"--cgm {args.cgm} cannot be combined with --pump {args.pump}: both are served through "
                               "ImpossiBLE, which connects an app to one provider. Use --pump simulator or faketandem")
    if args.pump != "faketandem" and args.pump_scenario:
        raise HarnessError("--pump-scenario is for --pump faketandem (the pod emulator replays no pump history)")
    if args.pump == "simulator" and args.pump_setup != "preseed":
        raise HarnessError("--pump-setup is for --pump faketandem, pod-dash or pod-o5")
    if args.pod_ref and not POD.mode_of(args.pump):
        raise HarnessError("--pod-ref is for --pump pod-dash or pod-o5")
    if args.nightscout and args.target != "sim":
        raise HarnessError("--nightscout needs --mode simulator: its certificate is trusted in the harness's simulator "
                           "and nowhere else, and it listens on this Mac's loopback")
    if args.nightscout and app.key != "trio":
        raise HarnessError(f"--nightscout is for Trio: the harness has no flow for {app.name}'s Nightscout service")
    from . import rounds as R
    args.pump_scenarios = R.parse(args.pump_scenario)    # a typo fails now, not after the build; settled after checkout
    if args.watch_model and args.target == "sim":
        from . import watch as WT
        args.watch_model = WT.resolve_model(args.watch_model)    # a typo fails now, not after the build
    if not args.pr and not args.branch and not args.in_place and not args.yes:
        ans = _ask(f"PR URL ({app.name} or submodule), branch name, or blank for the current checkout", default="")
        if ans.startswith("http") or "#" in ans:
            args.pr = ans
        elif ans:
            args.branch = ans

    # The device lock (harness/busy.py) says who drives the target; `th busy` and the web UI read it. Released
    # before the hand-off below, so an interactive session left open afterwards never holds the device.
    from contextlib import nullcontext
    from . import busy
    what = f"trio-test-e2e{'' if app.key == 'trio' else ' --app ' + app.key} {args.pr or args.branch or 'in-place'}" \
        + (" + cherry-picks" if args.cherry_pick else "")
    with nullcontext() if args.checkout_only else busy.hold(args.target, what, mode=args.mode):
        rc, run, pr_url, notes = run_stages(args)
    if rc or run is None:
        return rc
    inside_claude = bool(os.environ.get("CLAUDECODE"))
    if args.agent is None:
        args.agent = (not inside_claude) and _tty() and shutil.which("claude") is not None
    if args.agent and not inside_claude:
        stage_comment(args, run, pr_url) if args.comment == "auto" else None
        hand_off_to_agent(run, pr_url, args.mode, watch=args.watch, pump=args.pump, cgm=args.cgm,
                          nightscout=args.nightscout)   # execs claude; the PR-comment question is asked there
    stage_comment(args, run, pr_url)
    print("\nNext (Claude / trio-test-e2e skill): read pr.md, exercise the described changes with ./trio-test-harness, then publish "
          "report.html as an Artifact and `./trio-test-harness report pr <PR> --artifact-url <link>` if the user agrees.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
