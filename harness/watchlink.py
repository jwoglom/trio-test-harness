"""The phone↔watch link of a run with the watch: whether it held, when it dropped, and the evidence.

    th watch status                 # ... and a `link:` line (a few seconds; works in a job's sandbox)
    th watch link [--system-log]    # the check on its own, with its evidence lines
    th watch link --record          # a job's agent: write a lost link into the run, once
    th watch link --blocked "..."   # a job's agent: a watch step the lost link kept it from running
    th watch evidence --run DIR     # the job, after its agent: save the evidence into DIR/watch-link/

The link is WatchConnectivity between the app on the phone simulator and its Watch app on the paired watch
simulator. It can drop in the middle of a run with nothing the run did to the pairing: the phone's WCSession then
reports no paired watch or no Watch app (`isPaired` / `isWatchAppInstalled` false), the watch's requests still
arrive, and the phone's replies are dropped. That is the known issue in docs/HANDOFF.md ("Watch pairing"), which there
followed a re-pair. Relaunching the apps does not bring it back, so a run that loses it has lost its remaining watch
steps to the test environment, not to the change under test.

Detection (`decide`) reads events in time order:
  app      the app's own log. Trio's phone side (category Watch; watchManager in older Trio, with emoji):
           up        "Watch reachable: true", "Watch session activated, state 2, reachable: true"
           down      "Watch reachable: false", "... reachable: false", "Watch state skipped: session not activated"
           gone      "Watch state skipped: no watch paired or app not installed", "No watch paired",
                     "Trio watch app not installed" (older: "No Watch is paired", "Trio Watch app is"): the phone's
                     WCSession says isPaired or isWatchAppInstalled is false
           ack       "Watch not reachable, acknowledgment not sent" (a reply to the watch dropped; its guard is
                     isReachable alone, so it is a down, shown as evidence, never a lost link by itself)
           Older Trio's "Skipping setupWatchState - No Watch is paired or app not installed" is a down: its guard
           also has isReachable. TRIO_PATTERNS says which guard is behind each line.
           inbound   "Watch requested ..." (the watch's request arrived)
           Loop's WatchDataManager logs nothing about its session (it returns early in silence), so Loop has no app
           events; its link is read from wcd and the pair alone.
  wcd      the phone's WatchConnectivity daemon in the system log: `iOSApplicationsWithWatchAppInstalled: {( <app> )}`
           is up, `{()}` (or a set without the app) and `isPaired: NO` are gone. The same line showed the HANDOFF
           issue. Only `th watch evidence` and `th watch link --system-log` read it (`log show` takes 20 s to minutes).
  pair     `simctl list pairs` and whether the Watch app is on the watch, at the start of the run and now: a pair that
           was connected and is not (both simulators booted), or a Watch app that is gone, is gone.
The link is "lost" when, after the last up, there is a gone (from the app, wcd or the pair); "never" when there is a
gone and no up at all (the phone never linked the Watch app in this run); "ok" when the last word is an up or only soft
downs, dropped replies included (reachability is false whenever the Watch app is not in front, and a change under test
may break the reply path itself, which must not read as the environment's); else "unknown". Soft downs after the last
up are listed in `soft`, and dropped replies also in a lost link's reason and evidence.
A pair snapshot counts as up only for an app that logs nothing itself, since simctl kept showing the pair connected
through the HANDOFF issue. Drops that came back between two ups are kept as `drops`, not as a lost link.

Evidence (`collect`, `th watch evidence`): the CI job (its "Watch link evidence" step, which runs whatever the agent
step did) and the web UI's job (after the agent, also on a timeout) save into <run>/watch-link/:
  phone-system.log      the phone simulator's system log over the run: wcd, ids_simd (the simulators' stand-in for IDS,
                        which carries WatchConnectivity between them, and their pairing state), nanoregistryd (the
                        pairing registry), appconduitd (which Watch apps are on the watch), pairedsyncd,
                        nanoappregistryd, the WatchConnectivity framework in any process (subsystem com.apple.wcd), and
                        the app's watch categories (Loop's WatchDataManager is only here)
  watch-system.log      the watch simulator's: wcd, ids_simd, nanoregistryd, subsystem com.apple.wcd
  pair-start.json       the pair's state and both apps' install state when the run launched them (pipeline)
  pair-end.json         the same at the end
  app-watch-session.log the app's own watch-session lines over the run (Trio's log: its [Watch] lines, the Watch app's
                        [Watch/…] lines, its older watch_log.txt)
  link.json             the detection, with every event it used
Every file is redacted (`redact`: the pair's UDIDs and the simulators' names become <phone-udid>, <phone>, ...; other
UUIDs <uuid-N>; e-mail addresses (Apple IDs), tokens, long hex and base64 blobs, home folders and the Mac's name are
removed) and capped at MAX_BYTES, keeping the part around the drop. A log that cannot be read is noted in link.json's
`missing`; nothing here fails a job.

Process names: the daemons' launchd plists and binaries in the iOS and watchOS simulator runtimes
(System/Library/LaunchDaemons: com.apple.wcd, com.apple.ids_simd, com.apple.nanoregistryd; on the phone also
System/Library/NanoLaunchDaemons, which run once a watch is paired: appconduitd, pairedsyncd, nanoappregistryd). wcd
logs `iOSApplicationsWithWatchAppInstalled` itself, through WatchConnectivity's wc_log; the subsystem com.apple.wcd is
read from WatchConnectivity.framework's strings ("com.apple.wcd", "PushKit"), not yet from a live log.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

UP, DOWN, GONE, ACK, INBOUND = "up", "down", "gone", "ack-dropped", "inbound"
LOST, NEVER, OK, UNKNOWN = "lost", "never", "ok", "unknown"
PROBLEM_STATES = (LOST, NEVER)
STEP_LOST, STEP_NEVER, STEP_BLOCKED = "watch-link-lost", "watch-link-never", "blocked-by-environment"
DIR_NAME = "watch-link"
MAX_BYTES = 2_000_000           # per evidence file
LOG_TIMEOUT = 300               # seconds for one simulator's `log show`

PHONE_PROCESSES = ("wcd", "ids_simd", "nanoregistryd", "appconduitd", "pairedsyncd", "nanoappregistryd")
WATCH_PROCESSES = ("wcd", "ids_simd", "nanoregistryd")
WC_SUBSYSTEM = "com.apple.wcd"
APP_CATEGORIES = ("Watch", "watchManager", "WatchDataManager")

# Trio's phone side, both wordings (current, PR #1648's head included: category Watch; older: watchManager, with
# emoji), matched on the message alone. Each kind follows the guard in front of its log call in AppleWatchManager.swift:
#   gone  current  "Watch state skipped: no watch paired or app not installed"  setupWatchState: isPaired, isWatchAppInstalled
#         current  "No watch paired" / "Trio watch app not installed"           buildWatchStatePayload: isPaired / isWatchAppInstalled
#         older    "⌚️❌ No Watch is paired" / "⌚️❌ Trio Watch app is" (sic)     sendDataToWatch: isPaired / isWatchAppInstalled
#   down  older    "⌚️❌ Skipping setupWatchState - No Watch is paired or app not installed": its guard also has isReachable,
#                  so it fires whenever the Watch app is not in front; and every reachability false, a session not
#                  activated, a failed activation
#   ack   both     "Watch not reachable, acknowledgment not sent" / "⌚️ Watch not reachable for acknowledgment":
#                  sendAcknowledgment's guard is isReachable alone, so a dropped reply is a down too, never a gone
#   up    both     reachability true (sessionReachabilityDidChange, and after activation)
# "Watch session set up, paired: false" (older: "Phone session setup - isPaired: false") is read before activation
# completes, when isPaired is not yet valid, so it is no event. The Watch app's own lines (categories Watch/…: "Phone
# reachable: true") are left out before these are tried.
TRIO_PATTERNS = (
    (GONE, re.compile(r"^Watch state skipped: no watch paired or app not installed$|^\W*No watch paired\s*$|^\W*No "
                      r"Watch is paired\s*$|^\W*Trio watch app not installed\s*$|^\W*Trio Watch app is\s*$", re.I)),
    (ACK, re.compile(r"Watch not reachable, acknowledgment not sent|Watch not reachable for acknowledgment")),
    (UP, re.compile(r"Watch reachable: true|Watch session activated, state \d+, reachable: true|Phone reachability "
                    r"changed: true|Phone isReachable after activation: true")),
    (DOWN, re.compile(r"Watch reachable: false|Watch session activated, state \d+, reachable: false|Phone reachability "
                      r"changed: false|Phone isReachable after activation: false|Watch session activation failed|Phone "
                      r"session activation failed|Watch state skipped: session not activated|Skipping setupWatchState - "
                      r"Watch session not activated|Skipping setupWatchState - No Watch is paired or app not installed")),
    (INBOUND, re.compile(r"Watch requested |Received .{1,60} from watch|from watch:", re.I)),
)
WATCH_SIDE = re.compile(r"\[Watch/[^\]]*\]")
WATCH_LINE = re.compile(r"\[(?:Watch(?:/[^\]]*)?|watchManager|WatchLog)\]|AppleWatchManager|WatchLogIngest")
WCD_APPS = re.compile(r"iOSApplicationsWithWatchAppInstalled:\s*\{\((.*?)\)\}", re.S)
WCD_UNPAIRED = re.compile(r"\bisPaired: (?:NO|false|0)\b")


@dataclass
class Event:
    t: dt.datetime                  # timezone-aware
    kind: str                       # UP | DOWN | GONE | ACK | INBOUND
    source: str                     # app | wcd | pair
    text: str = ""

    def line(self) -> str:
        return f"{self.t:%H:%M:%S} {self.source}: {self.text}"


# ---------------- events from each source -----------------

def app_events(text: str | None, app: str = "trio") -> list[Event]:
    """Events from the app's own log text (harness/applogs.py's rendering). Loop logs nothing about its session."""
    if not text or app != "trio":
        return []
    from .applogs import _entries
    out = []
    for when, _lvl, entry in _entries(text):
        if when is None or WATCH_SIDE.search(entry):
            continue
        msg = _message(entry)
        for kind, pat in TRIO_PATTERNS:
            if pat.search(msg):
                out.append(Event(when, kind, "app", msg))
                break
    return out


def _message(entry: str) -> str:
    """An app log entry's message: what follows its `file - function - line - ` frame (a message can hold " - "
    itself: "Skipping setupWatchState - No Watch is paired ...")."""
    first = entry.splitlines()[0]
    parts = first.split(" - ", 3)
    return parts[3].strip() if len(parts) == 4 else first


def wcd_events(entries: list[dict], bundle_id: str | None = None) -> list[Event]:
    """Events from the phone's wcd lines ({"t": aware datetime or log's timestamp text, "process", "msg"})."""
    out = []
    for e in entries:
        if e.get("process", "wcd") != "wcd":
            continue
        t = e["t"] if isinstance(e["t"], dt.datetime) else parse_log_time(e["t"])
        if t is None:
            continue
        msg = e.get("msg", "")
        m = WCD_APPS.search(msg)
        if m:
            apps = re.findall(r'"([^"]+)"', m.group(1)) or [a for a in re.split(r"[\s,]+", m.group(1)) if a]
            linked = any(_same_app(a, bundle_id) for a in apps) if bundle_id else bool(apps)
            out.append(Event(t, UP if linked else GONE, "wcd",
                             "iOSApplicationsWithWatchAppInstalled: " + ("{( the app )}" if linked else
                                                                          "{()}" if not apps else "{( not the app )}")))
        elif WCD_UNPAIRED.search(msg):
            out.append(Event(t, GONE, "wcd", "isPaired: NO"))
    return out


def _same_app(listed: str, bundle_id: str) -> bool:
    """wcd's bundle id is the app's, give or take the team segment (a simulator build can have none:
    org.nightscout..trio): the same first and last parts. Trio (org.….trio) and Loop (com.….Loop) differ in both."""
    if listed == bundle_id:
        return True
    a, b = listed.split("."), bundle_id.split(".")
    return a[0] == b[0] and a[-1].lower() == b[-1].lower()


def pair_events(start: dict | None, now: dict | None) -> list[Event]:
    """Events from two pair snapshots (`pair_snapshot`): the start as up when it was connected with the Watch app on,
    and `now` as gone when that changed while both simulators run."""
    out = []
    if start and start.get("connected") and start.get("watch_app_installed"):
        out.append(Event(_time(start["t"]), UP, "pair", f"pair {start.get('state')}, Watch app installed"))
    if now and now.get("booted"):
        if start and start.get("connected") and not now.get("connected"):
            out.append(Event(_time(now["t"]), GONE, "pair", f"pair now {now.get('state') or 'gone'}"))
        if start and start.get("watch_app_installed") and now.get("watch_app_installed") is False:
            out.append(Event(_time(now["t"]), GONE, "pair", "the Watch app is no longer installed on the watch"))
        if start and start.get("pair_key") and now.get("pair_key") and start["pair_key"] != now["pair_key"]:
            out.append(Event(_time(now["t"]), GONE, "pair", "another phone + watch pair is in use than at the start"))
    return out


def parse_log_time(s: str) -> dt.datetime | None:
    """`log show`'s "2026-11-29 14:02:11.123456-0500" (also with a T), as an aware datetime."""
    m = re.match(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.\d+)?([+-]\d\d:?\d\d)?", s or "")
    if not m:
        return None
    t = dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
    if m.group(3):
        tz = m.group(3).replace(":", "")
        return t.replace(tzinfo=dt.timezone(dt.timedelta(hours=int(tz[:3]), minutes=int(tz[0] + tz[3:]))))
    return t.astimezone()


def _time(s) -> dt.datetime:
    t = s if isinstance(s, dt.datetime) else dt.datetime.fromisoformat(str(s))
    return t if t.tzinfo else t.astimezone()


# ---------------- the decision -----------------

def decide(events: list[Event], *, checked_at: dt.datetime | None = None) -> dict:
    """{"state": ok | lost | never | unknown, "lost_at", "last_ok", "confirmed_at", "reason", "drops", "evidence"}:
    see the module's docstring for the rules."""
    evs = sorted(events, key=lambda e: e.t)
    strong = any(e.source in ("app", "wcd") and e.kind in (UP, GONE, DOWN, ACK) for e in evs)
    ups = [i for i, e in enumerate(evs) if e.kind == UP and (e.source != "pair" or not strong)]
    last_up = ups[-1] if ups else None
    tail = evs[last_up + 1:] if last_up is not None else evs
    gone = [e for e in tail if e.kind == GONE]     # only a gone makes a lost link (module docstring)
    acks = [e for e in tail if e.kind == ACK]
    soft = [e for e in tail if e.kind in (DOWN, ACK)]
    res: dict = {"state": UNKNOWN, "lost_at": None, "last_ok": None, "confirmed_at": None, "reason": "",
                 "drops": _drops(evs, ups), "evidence": [], "soft": [e.line() for e in soft][-10:],
                 "checked_at": (checked_at or dt.datetime.now().astimezone()).isoformat(timespec="seconds"),
                 "events": len(evs)}
    if gone:
        bad = next(i for i, e in enumerate(evs) if (last_up is None or i > last_up) and e.kind in (DOWN, GONE, ACK))
        first_bad = evs[bad]
        confirmed = min(gone, key=lambda e: e.t)
        res["state"] = LOST if last_up is not None else NEVER
        res["confirmed_at"] = confirmed.t.isoformat(timespec="seconds")
        if last_up is not None:
            res["lost_at"] = first_bad.t.isoformat(timespec="seconds")
            ok = [e for e in evs[:bad] if e.kind in (UP, INBOUND)]
            res["last_ok"] = (ok[-1] if ok else evs[last_up]).t.isoformat(timespec="seconds")
        res["reason"] = _reason(gone, acks, any(e.kind == INBOUND for e in tail))
        picks: list[Event] = []
        for e in ([evs[last_up]] if last_up is not None else []) + [first_bad] + _firsts(gone + acks) + [tail[-1]]:
            if all(e is not p for p in picks):
                picks.append(e)
        res["evidence"] = [e.line() for e in sorted(picks, key=lambda e: e.t)][:10]
    elif last_up is not None:
        res["state"] = OK
        res["last_ok"] = evs[last_up].t.isoformat(timespec="seconds")
        res["reason"] = "the link was up" + (
            f"; since {soft[0].t:%H:%M:%S} the Watch app is not reachable (not in front)"
            + (f" and the phone dropped {len(acks)} replies to the watch" if acks else "")
            + ", which alone is no drop: only a lost paired watch or Watch app is" if soft else "")
        res["evidence"] = [e.line() for e in [evs[last_up]] + soft[-2:]]
    else:
        res["reason"] = ("no sign of the link either way" if not evs else
                         "the phone never reported the watch reachable, nor lost")
        res["evidence"] = [e.line() for e in evs[-3:]]
    return res


def _firsts(events: list[Event]) -> list[Event]:
    """The first event of each source and kind."""
    seen, out = set(), []
    for e in sorted(events, key=lambda e: e.t):
        if (e.source, e.kind) not in seen:
            seen.add((e.source, e.kind))
            out.append(e)
    return out


def _drops(evs: list[Event], ups: list[int]) -> list[dict]:
    """Gone periods that an up ended: [{"from", "to"}]. Before the first up is the launch, not a drop."""
    out = []
    for a, b in zip(ups, ups[1:]):
        between = evs[a + 1:b]
        if any(e.kind == GONE for e in between):
            first = next(e for e in between if e.kind in (DOWN, GONE, ACK))
            out.append({"from": first.t.isoformat(timespec="seconds"), "to": evs[b].t.isoformat(timespec="seconds")})
    return out


def _reason(gone: list[Event], acks: list[Event], inbound: bool) -> str:
    parts = []
    by = {e.source for e in gone}
    if "app" in by:
        parts.append("the phone app's WatchConnectivity session no longer saw a paired watch with its Watch app "
                     "installed (isPaired / isWatchAppInstalled false)")
    if "wcd" in by:
        parts.append("the phone's wcd no longer listed the app as having its Watch app installed")
    for e in gone:
        if e.source == "pair":
            parts.append(e.text)
    if acks:        # supporting evidence only: a reply is dropped whenever the watch is not reachable
        parts.append(f"the phone also dropped {len(acks)} replies to the watch"
                     + (" while the watch's requests still arrived" if inbound else ""))
    return "; ".join(dict.fromkeys(parts))


def summary_line(res: dict) -> str:
    """One line for `watch status` and the job's log."""
    def hm(key):
        return _time(res[key]).strftime("%H:%M:%S") if res.get(key) else "?"
    state = res.get("state")
    if state == LOST:
        return (f"link: LOST at {hm('lost_at')} (working until {hm('last_ok')}): {res.get('reason')}. An environment "
                "problem: relaunching does not bring it back; stop the watch steps (ci/agent-watch.md)")
    if state == NEVER:
        return f"link: NEVER established in this run: {res.get('reason')}. An environment problem"
    if state == OK:
        return f"link: ok ({res.get('reason')}; last up {hm('last_ok')})"
    return f"link: unknown ({res.get('reason')})"


# ---------------- redaction -----------------

UUID_RE = re.compile(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
TOKEN_RE = re.compile(r"(?i)\b((?:push|auth|access|session|device|apns|bearer|id)?[-_ ]?token)(\s*[:=]\s*|\s+)"
                      r"(<[^>]{6,}>|[\"']?[A-Za-z0-9+/=_.:-]{8,}[\"']?)")
URI_RE = re.compile(r"\b(mailto|tel|token|device|pushToken):[^\s,;)\]>\"']+", re.I)
HEX_RE = re.compile(r"\b[0-9A-Fa-f]{32,}\b|<(?:[0-9a-f]{8}\s?){4,}>")
B64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")
PHONE_RE = re.compile(r"(?<![\w.])\+\d{8,15}\b")
HOME_RE = re.compile(r"/Users/[^/\s\"']+")


class Redactor:
    """Replaces what identifies a machine, a simulator or a person in log text: `names` ({exact text: label}) first
    (the pair's UDIDs and the simulators' names), then any other UUID with a numbered <uuid-N> (the same UUID keeps its
    number within one Redactor, so lines can still be followed), e-mail addresses (Apple IDs), tokens, long hex and
    base64 blobs, phone numbers, home folders and the Mac's own name."""

    def __init__(self, names: dict[str, str] | None = None):
        self.names = {k: v for k, v in (names or {}).items() if k and len(k) >= 4}
        for host in _host_names():
            self.names.setdefault(host, "<host>")
        self._uuids: dict[str, str] = {}

    def __call__(self, text: str) -> str:
        for k in sorted(self.names, key=len, reverse=True):
            text = re.sub(re.escape(k), self.names[k], text, flags=re.I if UUID_RE.fullmatch(k) else 0)
        text = UUID_RE.sub(self._uuid, text)
        text = URI_RE.sub(lambda m: f"{m.group(1)}:<redacted>", text)
        text = EMAIL_RE.sub("<email>", text)
        text = TOKEN_RE.sub(_token, text)
        text = HEX_RE.sub("<hex>", text)
        text = B64_RE.sub(lambda m: "<data>" if _looks_encoded(m.group(0)) else m.group(0), text)
        text = PHONE_RE.sub("<phone-number>", text)
        return HOME_RE.sub("~", text)

    def _uuid(self, m: re.Match) -> str:
        key = m.group(0).upper()
        if key not in self._uuids:
            self._uuids[key] = f"<uuid-{len(self._uuids) + 1}>"
        return self._uuids[key]


def _token(m: re.Match) -> str:
    """A token's value, unless "token" is only followed by a word ("token received"): a value after a space alone
    must look like one (16+ characters with a digit)."""
    value = m.group(3)
    if m.group(2).strip() or value.startswith("<") or (len(value) >= 16 and re.search(r"\d", value)):
        return f"{m.group(1)}{m.group(2)}<token>"
    return m.group(0)


def _looks_encoded(s: str) -> bool:
    """Base64 rather than a path or a long name: digits in it, few slashes."""
    return sum(c.isdigit() for c in s) >= 4 and s.count("/") <= len(s) // 10


def redact(text: str, names: dict[str, str] | None = None) -> str:
    return Redactor(names)(text)


def _host_names() -> list[str]:
    try:
        h = socket.gethostname()
    except OSError:
        return []
    return [n for n in {h, h.split(".")[0]} if len(n) >= 4 and n.lower() not in ("localhost", "local")]


# ---------------- the run's environment notes (report, PR comment, job summary) -----------------

def _problem(meta: dict, steps: list[dict]) -> tuple[str, dict, list[str]] | None:
    """(state, watch_link, blocked steps' notes) of a lost or never-made link: run.json's watch_link, or the step the
    agent recorded when the end-of-run check no longer sees it. None when the link held."""
    wl = meta.get("watch_link") or {}
    recorded = [s for s in steps if s.get("action") in (STEP_LOST, STEP_NEVER)]
    blocked = [s.get("what") or s.get("note", "") for s in steps if s.get("action") == STEP_BLOCKED]
    state = wl.get("state")
    if state not in PROBLEM_STATES and not recorded:
        return None
    if state not in PROBLEM_STATES:
        wl = recorded[0].get("watch_link") or {}
        state = wl.get("state") or (NEVER if recorded[0]["action"] == STEP_NEVER else LOST)
    return state, wl, blocked


def _hm(wl: dict, key: str) -> str | None:
    try:
        return _time(wl[key]).strftime("%H:%M:%S")
    except (KeyError, TypeError, ValueError):
        return None


def environment_headline(meta: dict, steps: list[dict]) -> str | None:
    """A few words for a status line: "the phone–watch link dropped at 14:02:11"; None when there was no problem."""
    p = _problem(meta, steps)
    if not p:
        return None
    state, wl, _ = p
    if state == NEVER:
        return "the phone and the watch were never linked"
    return "the phone–watch link dropped" + (f" at {_hm(wl, 'lost_at')}" if _hm(wl, "lost_at") else "")


def environment_notes(meta: dict, steps: list[dict]) -> list[str]:
    """Sentences for a run's environment problem, apart from the PR's verdict; empty when there was none. A lost or
    never-made watch link (run.json's watch_link, or a step the agent recorded) and the watch steps it blocked."""
    p = _problem(meta, steps)
    if not p:
        return []
    state, wl, blocked = p
    if state == NEVER:
        first = ("The phone and the watch were never linked in this run: " + (wl.get("reason") or "the phone did not "
                 "see the Watch app") + ".")
    else:
        when = f" at {_hm(wl, 'lost_at')}" if _hm(wl, "lost_at") else ""
        since = f" (it worked until {_hm(wl, 'last_ok')})" if _hm(wl, "last_ok") else ""
        first = f"The phone–watch link dropped{when}{since}: " + (wl.get("reason") or "see the run's steps") + "."
    notes = [first + " This is a failure of the test environment (the simulators), not of the change under test: "
             "the watch checks after it did not run, and the verdict covers only what ran."]
    if blocked:
        notes.append("Watch steps blocked by it: " + "; ".join(b for b in blocked if b) + ".")
    notes.append(f"Evidence: `{DIR_NAME}/` in the run (system logs of wcd and the pairing daemons, the pair's state at "
                 "the start and the end, the app's watch-session lines); see docs/HANDOFF.md, \"Watch pairing\".")
    return notes


def qualify_verdict(label: str, meta: dict, steps: list[dict]) -> str:
    """The reviewer's verdict label, marked partial, in the words of `environment_headline`, when the environment
    failed part of the run."""
    headline = environment_headline(meta, steps)
    return f"{label} (for what ran: {headline}, an environment problem)" if headline else label


# ---------------- the devices (simctl; outside or inside a job's sandbox) -----------------

def _pair_now() -> tuple[str, str, str, dict] | None:
    """(watch udid, phone udid, pair id, pair) of the pair in use, or None."""
    from . import watch as W, xcode
    cur = W.current_pair()
    if not cur:
        return None
    for pid, p in xcode.list_pairs().items():
        if p["watch"]["udid"] == cur[0] and p["phone"]["udid"] == cur[1]:
            return cur[0], cur[1], pid, p
    return None


def pair_snapshot(bundle_id: str | None) -> dict:
    """The pair in use, without identifiers: its state, both simulators' state and model, whether each app is
    installed. `pair_key` tells two pairs apart without naming them."""
    import hashlib
    from . import watch as W
    snap: dict = {"t": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    found = _pair_now()
    if not found:
        return {**snap, "state": None, "connected": False, "booted": False, "note": "no phone + watch pair in use"}
    watch, phone, pid, p = found
    state = p.get("state", "")
    snap.update(state=state, connected="connected" in state and "disconnected" not in state,
                phone={"state": p["phone"].get("state")}, watch={"state": p["watch"].get("state")},
                booted=p["phone"].get("state") == "Booted" and p["watch"].get("state") == "Booted",
                pair_key=hashlib.sha1(f"{watch}{phone}".encode()).hexdigest()[:8])
    try:
        snap["watch"]["model"] = W.model_name(watch)
    except Exception:  # noqa: BLE001 - the model is a courtesy
        pass
    if bundle_id and snap["booted"]:
        try:
            snap["phone_app_installed"] = installed(phone, bundle_id)
            snap["watch_app_installed"] = installed(watch, W.watch_bundle_id(bundle_id))
        except Exception as e:  # noqa: BLE001
            snap["note"] = f"install state not read: {type(e).__name__}"
    return snap


def installed(udid: str, bundle_id: str) -> bool | None:
    """Whether the app is on the simulator: None when simctl could not say (another error than a missing app, such as
    a sandbox refusing it), so that only a real "not installed" counts as the Watch app gone."""
    from . import xcode
    cp = xcode.xcrun(["simctl", "get_app_container", udid, bundle_id], check=False, quiet=True)
    if cp.returncode == 0:
        return True
    err = (cp.stderr or "") + (cp.stdout or "")
    return False if re.search(r"No such file or directory|not installed|code=2\)", err) else None


def redaction_names() -> dict[str, str]:
    """The pair's UDIDs, pair id and simulator names -> labels, for `Redactor`."""
    from . import xcode
    found = _pair_now()
    if not found:
        return {}
    watch, phone, pid, p = found
    names = {watch: "<watch-udid>", phone: "<phone-udid>", pid: "<pair-id>",
             p["watch"].get("name", ""): "<watch>", p["phone"].get("name", ""): "<phone>"}
    try:            # every harness simulator's name (another model's pair can be named in a log too)
        from .config import CONFIG
        for d in xcode.list_devices():
            if d.get("name", "").startswith((CONFIG.get("TH_SIM_NAME"), CONFIG.get("TH_WATCH_SIM_NAME"))):
                names.setdefault(d["name"], "<simulator>")
    except Exception:  # noqa: BLE001
        pass
    return names


# ---------------- the run -----------------

def run_start(run) -> dt.datetime:
    created = (run.meta or {}).get("created") if run else None
    try:
        return _time(created) if created else dt.datetime.now().astimezone() - dt.timedelta(hours=2)
    except ValueError:
        return dt.datetime.now().astimezone() - dt.timedelta(hours=2)


def run_app(run) -> tuple[str, str | None]:
    """(app key, phone bundle id) of the run: run.json, else the last build."""
    from . import apps
    meta = run.meta if run else {}
    build = meta.get("build") if isinstance(meta.get("build"), dict) else {}
    key = meta.get("app") or build.get("app") or apps.current().key
    bundle = build.get("bundle_id")
    if not bundle:
        from .build import BuildInfo
        bi = BuildInfo.load(apps.get(key))
        bundle = bi.bundle_id if bi else None
    return key, bundle


def app_log_text(bundle_id: str | None, app: str) -> str | None:
    """Trio's own log and its older Watch log, merged (through the simulator's daemon when one runs); None for Loop."""
    if app != "trio" or not bundle_id:
        return None
    from . import applogs as A
    texts = A.read_logs("sim", bundle_id, ["trio", "watch"])
    lines = A.query(texts, lines=None)
    return "\n".join(re.sub(r"^\[(trio|watch)\] ", "", line) for line in lines)


def save_snapshot(run, phase: str) -> dict | None:
    """<run>/watch-link/pair-<phase>.json; never raises (the pipeline calls it at launch)."""
    try:
        _, bundle = run_app(run)
        snap = pair_snapshot(bundle)
        d = run.path / DIR_NAME
        d.mkdir(parents=True, exist_ok=True)
        (d / f"pair-{phase}.json").write_text(json.dumps(snap, indent=1) + "\n")
        return snap
    except Exception as e:  # noqa: BLE001 - evidence must never fail a run
        from .util import log
        log(f"watch link: the pair's {phase} state was not saved: {type(e).__name__}: {e}")
        return None


def check(run=None, *, system_log: bool = False, since: dt.datetime | None = None) -> dict:
    """The link now, from what is cheap to read (inside a job's sandbox too): the app's log through the simulator's
    daemon, the pair's state, the Watch app's install state; with `system_log`, also the phone's wcd lines (`log show`
    through the daemon: 20 s to minutes). Loop logs nothing about its session, so for Loop wcd is always read."""
    app, bundle = run_app(run)
    since = since or run_start(run)
    events: list[Event] = []
    notes = []
    try:
        events += [e for e in app_events(app_log_text(bundle, app), app) if e.t >= since]
    except Exception as e:  # noqa: BLE001 - a source that cannot be read leaves the others
        notes.append(f"the app's log was not read: {type(e).__name__}: {e}")
    start = None
    if run is not None and (run.path / DIR_NAME / "pair-start.json").exists():
        try:
            start = json.loads((run.path / DIR_NAME / "pair-start.json").read_text())
        except ValueError:
            pass
    try:
        now = pair_snapshot(bundle)
    except Exception as e:  # noqa: BLE001
        now = {}
        notes.append(f"the pair's state was not read: {type(e).__name__}: {e}")
    events += pair_events(start, now)
    if system_log or app != "trio":
        try:
            from . import appdebug
            got = appdebug.call("sim", "oslog_entries", "wcd", since.strftime("%Y-%m-%d %H:%M:%S"), "info", None, True)
            events += wcd_events([{**e, "process": "wcd"} for e in got], bundle)
        except Exception as e:  # noqa: BLE001
            notes.append(f"the phone's wcd lines were not read: {type(e).__name__}: {e}")
    res = decide(events)
    res.update(by="check", app=app, pair={"start": (start or {}).get("state"), "now": now.get("state")},
               watch_app_installed={"start": (start or {}).get("watch_app_installed"),
                                    "now": now.get("watch_app_installed")})
    try:
        red = Redactor(redaction_names())
    except Exception:  # noqa: BLE001 - UUIDs and the rest are still replaced
        red = Redactor()
    res["evidence"] = [red(x) for x in res["evidence"]]
    res["reason"] = red(res["reason"])
    if notes:
        res["missing"] = [red(n) for n in notes]
    return res


def record(run, res: dict) -> dict | None:
    """Writes a lost or never-made link into the run: run.json's watch_link and one step (only the first time; a
    later call updates run.json alone). Returns the step written, or None."""
    run.update_meta(watch_link={k: v for k, v in res.items() if k != "all_events"})
    if res.get("state") not in PROBLEM_STATES:
        return None
    if any(s.get("action") in (STEP_LOST, STEP_NEVER) for s in run.steps()):
        return None
    action = STEP_LOST if res["state"] == LOST else STEP_NEVER
    note = summary_line(res).split(". An environment problem")[0].replace("link: ", "Watch link ", 1) + \
        " (environment problem, not the change under test)"
    keep = {k: res.get(k) for k in ("state", "lost_at", "last_ok", "confirmed_at", "reason")}
    return run.log_step(action, note, environment=True, at=res.get("lost_at") or res.get("confirmed_at"),
                        watch_link=keep)


def record_blocked(run, what: str) -> dict:
    return run.log_step(STEP_BLOCKED, f"Not run, the watch link was lost (environment): {what}", environment=True,
                        what=what)


# ---------------- end of run: the evidence -----------------

def _log_show(udid: str, start: dt.datetime, predicate: str, timeout: int = LOG_TIMEOUT) -> list[dict]:
    """The simulator's system log entries since `start` matching `predicate`, oldest first, each {"t", "process",
    "pid", "type", "subsystem", "category", "msg"}. Raises HarnessError when `log show` fails."""
    from . import xcode
    from .appdebug import TYPES
    from .util import HarnessError
    cmd = ["xcrun", "simctl", "spawn", udid, "log", "show", "--style", "ndjson", "--info",
           "--start", start.strftime("%Y-%m-%d %H:%M:%S"), "--predicate", predicate]
    with tempfile.TemporaryFile("w+") as out:
        try:
            cp = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE, text=True, timeout=timeout,
                                env={**os.environ, **xcode.developer_env()})
        except subprocess.TimeoutExpired:
            raise HarnessError(f"log show did not finish in {timeout} s") from None
        out.seek(0)
        entries = []
        for line in out:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("eventType", "logEvent") != "logEvent" or "eventMessage" not in e:
                continue
            entries.append({"t": e.get("timestamp", ""), "process": Path(e.get("processImagePath") or "?").name,
                            "pid": e.get("processID"), "type": TYPES.get(e.get("messageType"), "?"),
                            "subsystem": e.get("subsystem", ""), "category": e.get("category", ""),
                            "msg": e.get("eventMessage", "")})
    if cp.returncode != 0 and not entries:
        raise HarnessError(f"log show failed ({cp.returncode}): {(cp.stderr or '')[-300:]}")
    return entries


def system_predicate(processes: tuple[str, ...], app_process: str | None = None) -> str:
    procs = ", ".join(f'"{p}"' for p in processes)
    pred = f'process IN {{{procs}}} OR subsystem BEGINSWITH "{WC_SUBSYSTEM}"'
    if app_process:
        cats = ", ".join(f'"{c}"' for c in APP_CATEGORIES)
        pred += f' OR (process == "{app_process}" AND category IN {{{cats}}})'
    return pred


def _format_sys(e: dict) -> str:
    where = ":".join(x for x in (e.get("subsystem"), e.get("category")) if x)
    return f"{e['t']} {e['process']}[{e.get('pid')}] {e['type']} {where}: {e['msg']}".rstrip()


def bounded(lines: list[str], times: list[dt.datetime | None], focus: dt.datetime | None,
            max_bytes: int = MAX_BYTES) -> list[str]:
    """`lines` within max_bytes: all when they fit; else the start, the end and, around `focus` (the drop), as much as
    fits, with a line saying how many were left out at each cut."""
    sizes = [len(l.encode()) + 1 for l in lines]
    if sum(sizes) <= max_bytes:
        return lines
    keep = [False] * len(lines)

    def take(idx, budget):
        for i in idx:
            if budget < sizes[i]:
                break
            if not keep[i]:
                keep[i] = True
                budget -= sizes[i]
    n = len(lines)
    if focus is not None:
        at = next((i for i, t in enumerate(times) if t is not None and t >= focus), n - 1)
        take(range(0, n), max_bytes * 10 // 100)
        take(range(n - 1, -1, -1), max_bytes * 15 // 100)
        take(range(at, -1, -1), max_bytes * 35 // 100)
        take(range(at, n), max_bytes * 35 // 100)
    else:
        take(range(0, n), max_bytes // 4)
        take(range(n - 1, -1, -1), max_bytes * 3 // 4)
    out, gap = [], 0
    for i, line in enumerate(lines):
        if keep[i]:
            if gap:
                out.append(f"... {gap} lines left out here (the file is capped at {max_bytes // 1_000_000} MB) ...")
                gap = 0
            out.append(line)
        else:
            gap += 1
    if gap:
        out.append(f"... {gap} lines left out here (the file is capped at {max_bytes // 1_000_000} MB) ...")
    return out


def collect(run) -> dict:
    """The evidence into <run>/watch-link/ and the link's state into run.json (and a step, when lost): see the module's
    docstring. Every part is best effort; what could not be read is listed in the result's `missing`."""
    from . import apps, xcode
    from .util import log
    app, bundle = run_app(run)
    apps.select(app)
    d = run.path / DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    start = run_start(run) - dt.timedelta(minutes=1)
    missing: list[str] = []
    files: list[str] = []
    try:
        names = redaction_names()
    except Exception as e:  # noqa: BLE001
        names = {}
        missing.append(f"simulator names not read ({type(e).__name__}); UUIDs are still replaced")
    red = Redactor(names)

    # the pair now, beside the one the pipeline saved at launch
    try:
        end = pair_snapshot(bundle)
        (d / "pair-end.json").write_text(json.dumps(end, indent=1) + "\n")
        files.append("pair-end.json")
    except Exception as e:  # noqa: BLE001
        end = {}
        missing.append(f"pair-end.json: the pair's state was not read: {type(e).__name__}: {red(str(e))[:300]}")
    pstart = None
    if (d / "pair-start.json").exists():
        files.append("pair-start.json")
        try:
            pstart = json.loads((d / "pair-start.json").read_text())
        except ValueError:
            missing.append("pair-start.json unreadable")
    else:
        missing.append("pair-start.json: the run did not save the pair's state at launch")

    # the simulators' system logs
    try:
        found = _pair_now()
    except Exception:  # noqa: BLE001
        found = None
    sys_entries: dict[str, list[dict]] = {}
    app_process = apps.get(app).name
    for side, procs in (("phone", PHONE_PROCESSES), ("watch", WATCH_PROCESSES)):
        if not found:
            missing.append(f"{side}-system.log: no phone + watch pair in use")
            continue
        udid = found[1] if side == "phone" else found[0]
        if (found[3][side].get("state")) != "Booted":
            missing.append(f"{side}-system.log: the {side} simulator is not booted ({found[3][side].get('state')})")
            continue
        t0 = time.time()
        try:
            sys_entries[side] = _log_show(udid, start, system_predicate(procs, app_process if side == "phone" else None))
            log(f"watch link: {len(sys_entries[side])} system log entries from the {side} in {time.time() - t0:.0f} s")
        except Exception as e:  # noqa: BLE001
            missing.append(f"{side}-system.log: {type(e).__name__}: {red(str(e))[:300]}")

    # the app's own lines
    app_text = None
    try:
        app_text = app_log_text(bundle, app)
    except Exception as e:  # noqa: BLE001
        missing.append(f"app-watch-session.log: the app's log was not read: {type(e).__name__}: {red(str(e))[:300]}")

    # detection
    events = pair_events(pstart, end)
    events += [e for e in app_events(app_text, app) if e.t >= start]
    events += wcd_events(sys_entries.get("phone", []), bundle)
    res = decide(events)
    focus = _time(res["lost_at"] or res["confirmed_at"]) if (res.get("lost_at") or res.get("confirmed_at")) else None

    # the files, redacted and bounded
    for side, entries in sys_entries.items():
        lines = [red(_format_sys(e)) for e in entries]
        times = [parse_log_time(e["t"]) for e in entries]
        head = [f"# the {side} simulator's system log since {start:%Y-%m-%d %H:%M:%S %z}: "
                + system_predicate(PHONE_PROCESSES if side == "phone" else WATCH_PROCESSES,
                                   app_process if side == "phone" else None),
                f"# {len(entries)} entries; identifiers replaced (harness/watchlink.py)"]
        (d / f"{side}-system.log").write_text("\n".join(head + bounded(lines, times, focus)) + "\n")
        files.append(f"{side}-system.log")
    session_lines: list[str] = []
    session_times: list[dt.datetime | None] = []
    if app_text:
        from .applogs import _entries
        for when, _lvl, entry in _entries(app_text):
            if when is not None and when >= start and WATCH_LINE.search(entry):
                session_lines.append(red(entry))
                session_times.append(when)
        hdr = [f"# {apps.get(app).name}'s own watch-session lines since {start:%Y-%m-%d %H:%M:%S %z} (its log: the phone's "
               "[Watch] lines and the Watch app's [Watch/…] lines; identifiers replaced)"]
    else:
        loop = [e for e in sys_entries.get("phone", []) if e["process"] == app_process]
        session_lines = [red(_format_sys(e)) for e in loop]
        session_times = [parse_log_time(e["t"]) for e in loop]
        hdr = [f"# {apps.get(app).name} logs its watch session (WatchDataManager) to the system log only; these are its "
               "lines from phone-system.log (it logs nothing about reachability or the Watch app's install state)"]
    if app_text is not None or app != "trio":
        (d / "app-watch-session.log").write_text("\n".join(hdr + bounded(session_lines, session_times, focus)) + "\n")
        files.append("app-watch-session.log")

    res = {**res, "by": "end-of-run", "app": app,
           "pair": {"start": (pstart or {}).get("state"), "end": end.get("state")},
           "watch_app_installed": {"start": (pstart or {}).get("watch_app_installed"),
                                   "end": end.get("watch_app_installed")},
           "files": [f"{DIR_NAME}/{f}" for f in files]}
    if missing:
        res["missing"] = missing
    res["evidence"] = [red(x) for x in res["evidence"]]
    res["reason"] = red(res["reason"])
    (d / "link.json").write_text(json.dumps({**res, "all_events": [red(e.line()) + f" [{e.kind}]"
                                                                   for e in sorted(events, key=lambda e: e.t)]},
                                            indent=1) + "\n")
    record(run, res)
    return res
