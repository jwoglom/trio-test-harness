"""Grant the app under test notification and AlarmKit (alarm) permission on the simulator.

`xcrun simctl privacy` grants neither, and an app whose onboarding the harness pre-seeds never asks for them (Trio
asks for notifications only in onboarding), so a run could not see a notification banner, the lock screen or an iOS 26
alarm. `th permissions grant` (and the pipeline's launch, unless `--permissions skip`) loads a small shim into the app
(harness/shims/THPermissions.swift) that asks for both once the app is active, the way the app's own onboarding would;
the harness answers iOS's prompts with "Allow". The grant is a real one: the simulator keeps it until the app is
uninstalled, and the app reads it like any other.

- The shim is loaded only into the launch that asks (SIMCTL_CHILD_DYLD_INSERT_LIBRARIES, joined with versionmock's and
  ImpossiBLE's), and only while this module's state names the app; it is inert without its config in the app's data
  container (Library/th-permissions/config.json).
- It writes what iOS answered to status.json beside the config: `th permissions status`.
- Compiled on first use with `xcrun swiftc` for this Mac's simulator architecture (and again when its source changes).
- The iOS 27 simulator answers AlarmKit's request with "denied" and never shows its prompt (a real phone shows it;
  https://developer.apple.com/forums/thread/849449). Switching the permission on in the Settings app works there, so
  when AlarmKit comes back denied, `grant_in_settings` opens the app's page in Settings, turns its alarm switch on, and
  launches the app with the shim once more to read what iOS now says.
"""
from __future__ import annotations

import hashlib
import platform
import re
import shutil
import time
from pathlib import Path

from .config import REPO_ROOT
from .util import HarnessError, log, read_json, run, write_json

SHIM_SOURCE = REPO_ROOT / "harness" / "shims" / "THPermissions.swift"
SHIM_INIT = REPO_ROOT / "harness" / "shims" / "THPermissionsInit.c"
WORK_DIR = REPO_ROOT / "runs" / ".tmp" / "permissions"
STATE_FILE = REPO_ROOT / "runs" / ".tmp" / "permissions.json"
CONTAINER_SUBDIR = "Library/th-permissions"
SHIM_NAME = "THPermissions"
MIN_IOS = "16.0"

NOTIFICATION_OPTIONS = ("alert", "sound", "badge", "criticalAlert", "provisional")
DEFAULT_NOTIFICATIONS = ("alert", "sound", "badge")       # what Trio's onboarding asks for (UserNotificationsManager)
ALLOW_LABELS = ["Allow"]
# What status.json says once iOS has answered (anything but notDetermined); "unavailable" = AlarmKit absent (< iOS 26).
GRANTED = {"notifications": ("authorized", "provisional", "ephemeral"), "alarmkit": ("authorized", "unavailable")}


# ---------------- the shim binary -----------------

def arch() -> str:
    m = platform.machine()
    return "arm64" if m in ("arm64", "aarch64") else "x86_64"


def shim_path() -> Path:
    """The shim for this Mac's simulators, compiled on first use (and again when its source changes)."""
    a = arch()
    digest = hashlib.sha256(SHIM_SOURCE.read_bytes() + SHIM_INIT.read_bytes()).hexdigest()[:12]
    out = WORK_DIR / f"{SHIM_NAME}-iphonesimulator-{a}-{digest}.dylib"
    if out.exists():
        return out
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    target = f"{a}-apple-ios{MIN_IOS}-simulator"
    init_obj = WORK_DIR / f"{SHIM_NAME}Init-{a}-{digest}.o"
    try:
        sdk = run(["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"], quiet=True).stdout.strip()
        run(["xcrun", "--sdk", "iphonesimulator", "clang", "-c", "-O1", "-target", target, "-isysroot", sdk,
             "-o", str(init_obj), str(SHIM_INIT)], timeout=300)
        run(["xcrun", "--sdk", "iphonesimulator", "swiftc", "-emit-library", "-swift-version", "5", "-O",
             "-target", target, "-sdk", sdk, "-module-name", SHIM_NAME,
             "-Xlinker", "-install_name", "-Xlinker", f"@rpath/{SHIM_NAME}.dylib",
             "-o", str(out), str(SHIM_SOURCE), str(init_obj)], timeout=600)
        run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(out)], timeout=60)
    except HarnessError:
        out.unlink(missing_ok=True)
        raise
    finally:
        init_obj.unlink(missing_ok=True)
    for stale in WORK_DIR.glob(f"{SHIM_NAME}-iphonesimulator-{a}-*.dylib"):
        if stale != out:
            stale.unlink(missing_ok=True)
    return out


# ---------------- config, state and status -----------------

def parse_notifications(value: str | None) -> list[str]:
    """--notifications: comma-separated options; "none" (or "") asks for no notification permission."""
    if value is None:
        return list(DEFAULT_NOTIFICATIONS)
    names = [v.strip() for v in value.split(",") if v.strip() and v.strip() != "none"]
    bad = [n for n in names if n not in NOTIFICATION_OPTIONS]
    if bad:
        raise HarnessError(f"unknown notification option(s) {', '.join(bad)} ({', '.join(NOTIFICATION_OPTIONS)})")
    return names


def config(notifications: list[str], alarmkit: bool) -> dict:
    return {"notifications": list(notifications), "alarmkit": bool(alarmkit)}


def current() -> dict | None:
    return read_json(STATE_FILE)


def container_dir(drv, bundle_id: str) -> Path:
    return drv.app_data_container(bundle_id) / CONTAINER_SUBDIR


def arm(drv, bundle_id: str, cfg: dict) -> Path:
    """Have the app's next simulator launch load the shim with `cfg`. The app must be installed (its data container
    holds the config); an older status.json goes, so a wait sees only this launch's answer."""
    if not drv.is_installed(bundle_id):
        raise HarnessError(f"{bundle_id} is not installed on the simulator; `th install` first")
    d = container_dir(drv, bundle_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "status.json").unlink(missing_ok=True)
    write_json(d / "config.json", cfg)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_json(STATE_FILE, {"bundle_id": bundle_id, "config": cfg})
    return d


def disarm(drv, bundle_id: str | None = None) -> None:
    """Later launches go without the shim. The running app keeps it, idle once it has asked; status.json stays."""
    state = current()
    STATE_FILE.unlink(missing_ok=True)
    bundle_id = bundle_id or (state or {}).get("bundle_id")
    if bundle_id and drv.is_installed(bundle_id):
        (container_dir(drv, bundle_id) / "config.json").unlink(missing_ok=True)


def simulator_launch_env(drv, bundle_id: str) -> dict[str, str]:
    """For SimulatorDriver.launch: the shim for an app armed with `arm`; nothing for any other app or when none is."""
    state = current()
    if not state or state.get("bundle_id") != bundle_id:
        return {}
    if not (container_dir(drv, bundle_id) / "config.json").exists():
        log("permissions: armed without a config in the app's container; launching without the shim")
        return {}
    return {"DYLD_INSERT_LIBRARIES": str(shim_path())}


def status(drv, bundle_id: str) -> dict | None:
    """What the shim last wrote (status.json), or None before it has written."""
    if not drv.is_installed(bundle_id):
        return None
    try:
        return read_json(container_dir(drv, bundle_id) / "status.json")
    except ValueError:      # caught mid-write
        return None


def _no_alarmkit(st: dict) -> bool:
    """The app cannot ask for AlarmKit (no usage description), so there is nothing to wait for or grant."""
    return any("NSAlarmKitUsageDescription" in e for e in st.get("errors") or [])


def answered(st: dict | None, cfg: dict) -> bool:
    """iOS has answered every prompt `cfg` asks for (granted or not)."""
    if not st:
        return False
    if cfg.get("notifications") and st.get("notifications") in (None, "notDetermined"):
        return False
    if cfg.get("alarmkit") and st.get("alarmkit") in (None, "notDetermined") and not _no_alarmkit(st):
        return False
    return True


def granted(st: dict | None, cfg: dict) -> bool:
    if not st:
        return False
    if cfg.get("notifications") and st.get("notifications") not in GRANTED["notifications"]:
        return False
    if cfg.get("alarmkit") and st.get("alarmkit") not in GRANTED["alarmkit"] and not _no_alarmkit(st):
        return False
    return True


def describe(st: dict | None) -> str:
    if not st:
        return "no answer from the shim (was the app launched with it? `th permissions grant`)"
    parts = [f"notifications {st.get('notifications')}"]
    if st.get("notifications") not in (None, "notDetermined"):
        parts.append(f"alert {st.get('alert')}, sound {st.get('sound')}, badge {st.get('badge')}, "
                     f"lock screen {st.get('lock_screen')}, critical {st.get('critical_alert')}")
    parts.append(f"alarmkit {st.get('alarmkit')}" + (" (switched on in Settings)" if st.get("alarmkit_via") else ""))
    if st.get("errors"):
        parts.append(f"errors: {'; '.join(st['errors'])}")
    return "; ".join(parts)


# ---------------- answering the prompts -----------------

def answer_prompts(drv, bundle_id: str, cfg: dict, flows, run=None, *, timeout: float = 60.0) -> dict | None:
    """Tap "Allow" on each iOS prompt until status.json shows every permission `cfg` asks for answered (or `timeout`).
    The app must have been launched armed (`arm`, then a launch). Returns the last status."""
    deadline = time.monotonic() + timeout
    st = None
    while time.monotonic() < deadline:
        st = status(drv, bundle_id)
        if answered(st, cfg):
            break
        try:
            flows.settle(drv, run, rounds=2, labels=ALLOW_LABELS)
        except Exception as e:  # noqa: BLE001 - a missed tap is retried; the status is the answer
            log(f"permissions: no tap this round: {e}")
        time.sleep(1.5)
    else:
        st = status(drv, bundle_id)
    return st


def grant(drv, bundle_id: str, flows, run=None, *, notifications: list[str] | None = None, alarmkit: bool = True,
          timeout: float = 60.0, relaunch: bool = True, settings: bool = True) -> dict | None:
    """Launch the app with the shim, allow what it asks for, and (with `relaunch`) start it again without the shim.
    AlarmKit denied without a prompt is switched on in Settings (unless `settings` is False).
    Returns the last status; a HarnessError when the shim never answered."""
    cfg = config(DEFAULT_NOTIFICATIONS if notifications is None else notifications, alarmkit)
    arm(drv, bundle_id, cfg)
    try:
        drv.launch(bundle_id)
        st = answer_prompts(drv, bundle_id, cfg, flows, run, timeout=timeout)
    finally:
        disarm(drv, bundle_id)
    if settings and needs_settings(st, cfg):
        log(f"permissions: {describe(st)}; switching AlarmKit on in Settings")
        st = merge_settings(st, grant_in_settings(drv, bundle_id, flows, run))
    log(f"permissions: {describe(st)}")
    if relaunch:
        drv.launch(bundle_id)
    if st is None:
        raise HarnessError("permissions: the shim never wrote its status; see `th logs` for [th-permissions] lines")
    return st


# ---------------- AlarmKit through the Settings app -----------------

SETTINGS_BUNDLE = "com.apple.Preferences"
# The app's own page in Settings, tried before walking there (simctl openurl; Settings ignores one it does not know).
SETTINGS_URLS = ("settings-navigation://com.apple.Settings.Apps/{bundle}", "App-prefs:{bundle}")
ALARM_SWITCH_TEXT = "Alarm"         # the app page's AlarmKit switch ("Alarms", "Alarms & Timers", ...)


def needs_settings(st: dict | None, cfg: dict) -> bool:
    """AlarmKit was asked for and iOS said no without asking (the simulator's missing prompt)."""
    return bool(cfg.get("alarmkit") and st and st.get("alarmkit") == "denied" and not _no_alarmkit(st))


def display_name(drv, bundle_id: str) -> str | None:
    """The name Settings lists the app under (CFBundleDisplayName, else CFBundleName), from `simctl appinfo`."""
    try:
        out = drv._simctl(["appinfo", drv.udid, bundle_id], check=False, quiet=True).stdout or ""
    except Exception:  # noqa: BLE001 - a fake or physical driver
        return None
    for key in ("CFBundleDisplayName", "CFBundleName"):
        m = re.search(rf'{key}\s*=\s*"?([^";\n]+?)"?;', out)
        if m:
            return m.group(1).strip()
    return None


def _visible(nodes, h: int) -> list:
    return [n for n in nodes if n.w > 0 and n.h > 0 and 0 <= n.center[1] <= h]


def _is_switch(n) -> bool:
    return "switch" in (n.role or "").lower()


def _alarm_switches(drv) -> list:
    _, h = drv.screen_size()
    return [n for n in _visible(drv.find(ALARM_SWITCH_TEXT), h) if _is_switch(n)]


def _labels_on_screen(drv, limit: int = 60) -> str:
    """What the screen shows, for the log when a step finds nothing: the labels in the accessibility tree."""
    seen: list[str] = []
    try:
        for n in drv.ui_tree():
            lab = n.label or n.identifier
            if lab and n.w > 0 and lab not in seen:
                seen.append(f"{lab} [{n.role}{'=' + n.value if n.value else ''}]" if _is_switch(n) else lab)
    except Exception as e:  # noqa: BLE001
        return f"(no tree: {e})"
    return "; ".join(seen[:limit])


def _shot(drv, run, label: str, note: str) -> None:
    if run is not None:
        try:
            run.log_step(label, note, drv.screenshot(run.shot_path(label)))
        except Exception as e:  # noqa: BLE001 - a screenshot is evidence, not a step
            log(f"permissions: no screenshot for {label}: {e}")


def _open_settings(drv) -> None:
    drv._simctl(["terminate", drv.udid, SETTINGS_BUNDLE], check=False, quiet=True)
    drv._simctl(["launch", drv.udid, SETTINGS_BUNDLE])
    time.sleep(2.5)


def _tap_row(drv, text: str, *, scrolls: int = 8) -> bool:
    """Scroll the current list until a row labelled exactly `text` shows (not a switch, not the search field), tap it."""
    _, h = drv.screen_size()
    for _ in range(scrolls + 1):
        rows = [n for n in _visible(drv.find(text, exact=True), h)
                if not _is_switch(n) and "search" not in (n.role or "").lower() and n.center[1] > h * 0.08]
        if rows:
            drv.tap(*rows[0].center)
            time.sleep(1.5)
            return True
        drv.scroll("down", 0.5)
        time.sleep(0.6)
    return False


def _walk_to_app_page(drv, app_name: str) -> bool:
    """Settings, from its top: Apps, then the app's row (or Settings' own search when the row is not in the list)."""
    _open_settings(drv)
    if not _tap_row(drv, "Apps"):
        log(f"permissions: Settings has no 'Apps' row; it shows: {_labels_on_screen(drv)}")
        return False
    if _tap_row(drv, app_name, scrolls=12):
        return True
    _, h = drv.screen_size()
    fields = [n for n in _visible(drv.ui_tree(), h) if "searchfield" in (n.role or "").lower().replace(" ", "")]
    if fields:
        drv.tap(*fields[0].center)
        time.sleep(0.8)
        drv.type_text(app_name)
        time.sleep(1.5)
        if _tap_row(drv, app_name, scrolls=2):
            return True
    log(f"permissions: no '{app_name}' row in Settings > Apps; it shows: {_labels_on_screen(drv)}")
    return False


def _find_alarm_switch(drv, scrolls: int = 4) -> list:
    for _ in range(scrolls + 1):
        found = _alarm_switches(drv)
        if found:
            return found
        drv.scroll("down", 0.4)
        time.sleep(0.6)
    return []


def settings_switch_on(drv, bundle_id: str, app_name: str | None = None, run=None) -> bool:
    """Turn the app's AlarmKit switch on in the Settings app. True once the switch reads on; Settings is closed after."""
    app_name = app_name or display_name(drv, bundle_id) or bundle_id.rsplit(".", 1)[-1]
    try:
        switches: list = []
        for url in SETTINGS_URLS:          # straight to the app's page, where Settings takes the link
            _open_settings(drv)
            try:
                drv.open_url(url.format(bundle=bundle_id))
            except Exception as e:  # noqa: BLE001 - an unknown scheme is only a missed shortcut
                log(f"permissions: Settings did not take {url.split(':')[0]}: links: {e}")
                continue
            time.sleep(2.0)
            switches = _alarm_switches(drv)
            if switches:
                break
        if not switches:
            if not _walk_to_app_page(drv, app_name):
                _shot(drv, run, "permissions-settings", f"Could not reach {app_name}'s page in Settings")
                return False
            switches = _find_alarm_switch(drv)
        if not switches:
            log(f"permissions: {app_name}'s page in Settings has no switch named like '{ALARM_SWITCH_TEXT}'; "
                f"it shows: {_labels_on_screen(drv)}")
            _shot(drv, run, "permissions-settings", f"No alarm switch on {app_name}'s page in Settings")
            return False
        sw = switches[0]
        log(f"permissions: Settings > {app_name}: '{sw.label or sw.identifier}' is {sw.value or '?'}")
        if sw.value not in ("1", "true", "on"):
            # A Settings switch row is as wide as the screen; the switch itself sits at its right end.
            drv.tap(sw.x + sw.w - max(sw.h // 2, 20), sw.center[1])
            time.sleep(1.2)
            after = _alarm_switches(drv)
            if after and after[0].value not in ("1", "true", "on"):
                drv.tap_element(after[0].label or after[0].identifier)
                time.sleep(1.2)
                after = _alarm_switches(drv)
            sw = after[0] if after else sw
        on = sw.value in ("1", "true", "on")
        _shot(drv, run, "permissions-settings",
              f"Settings > {app_name}: '{sw.label or sw.identifier}' {'on' if on else 'still off (' + str(sw.value) + ')'}")
        return on
    finally:
        drv._simctl(["terminate", drv.udid, SETTINGS_BUNDLE], check=False, quiet=True)


def grant_in_settings(drv, bundle_id: str, flows, run=None, *, app_name: str | None = None,
                      timeout: float = 30.0) -> dict | None:
    """Switch AlarmKit on in Settings, then launch the app with the shim (AlarmKit only) to read what iOS says now.
    Returns that status, or None when the switch could not be turned on. Leaves the app running."""
    if not settings_switch_on(drv, bundle_id, app_name, run):
        return None
    cfg = config([], True)
    arm(drv, bundle_id, cfg)
    try:
        drv.launch(bundle_id)
        st = answer_prompts(drv, bundle_id, cfg, flows, run, timeout=timeout)
    finally:
        disarm(drv, bundle_id)
    return st


def merge_settings(st: dict | None, after: dict | None) -> dict | None:
    """The first status with AlarmKit as the Settings pass left it."""
    if not after:
        return st
    out = dict(st or {})
    out["alarmkit"] = after.get("alarmkit")
    out["alarmkit_via"] = "settings"
    errs = [e for e in (out.get("errors") or []) if not e.startswith("alarmkit")] + \
           [e for e in (after.get("errors") or []) if e.startswith("alarmkit")]
    out["errors"] = errs
    return out


def clear(drv, bundle_id: str) -> None:
    """Forget everything here (the grant itself stays with the app until it is uninstalled)."""
    disarm(drv, bundle_id)
    if drv.is_installed(bundle_id):
        shutil.rmtree(container_dir(drv, bundle_id), ignore_errors=True)
