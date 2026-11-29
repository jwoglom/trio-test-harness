"""OmnipodKit's own screens, the same in Trio and Loop: the setup that pairs, primes and starts a pod (harness/pod.py
has the simulated pod). Heuristics, as the other flows are: prefer `th shot` + `th tap-text` when the screen does not
fit.

Facts (loopandlearn/OmnipodKit next-dev, OmnipodKit/PumpManagerUI) these flows rely on:
  * The app reaches the setup its own way (`open_pump_picker` and OMNIPOD_ROWS in flows/trio.py and flows/loop.py):
    Trio lists the pump as "Omnipod" (Classic, DASH, 5) under Insulet, accessibility id devicePickerItem-Omni
    (DeviceCatalog.swift); Loop's Add Pump chooser as "Omnipod" (the plugin's PumpManagerDisplayName).
  * The setup is one navigation stack (OmniUICoordinator): Pod Setup (Continue) -> Expiration Reminder (Next) ->
    Low Reservoir (Next) -> Insulin Type (Continue) -> Pod Type (a row per type: "Omnipod Classic", "Omnipod DASH",
    "Omnipod 5"; then "Confirm Pod Type", disabled until a row is chosen) -> for an Omnipod 5 only, Omnipod 5 Setup
    ("Ready to pair with an Omnipod 5 Pod.", Continue; without registration data built into the app it says "Tap
    'Continue' to download a certificate" instead, which the Simulator cannot do) -> Pair Pod -> Attach Pod ->
    Insert Cannula -> Check Cannula -> Setup Complete.
  * Pair Pod, Attach Pod and Insert Cannula each have one action button with the accessibility identifier
    button_next_action, whose label says where the step is. Pair Pod: "Pair pod." -> "Pairing." -> "Priming. Please
    wait." -> "Pod paired successfully. Continue.". Attach Pod: "Continue", which raises the alert "Confirm Pod
    Attachment" (Confirm). Insert Cannula: a slide button (the SlideButton package: a 60 pt thumb dragged from the
    left end of its track to the right end), "Slide Button to insert Cannula" -> "Inserting. Please wait." ->
    "Checking Insertion" -> "Cannula inserted successfully. Continue.". A failed step's label is the error's text,
    its button says Retry, and a "Deactivate Pod" button appears.
  * Check Cannula asks "Is the cannula inserted properly?" (Yes / No); Setup Complete ends with "Finish Setup".
  * Priming is 2.6 U and the cannula 0.5 U at the pod's own pace, as on a real pod: about a minute and about ten
    seconds. The pod's /status says what it has been told; progress 8 or 9 is a pod delivering basal.
"""
from __future__ import annotations

import time

from ..driver import Driver, UINode
from ..report import Run
from ..util import HarnessError, log

ACTION = "button_next_action"
POD_TYPE_ROWS = {"dash": "Omnipod DASH", "o5": "Omnipod 5"}
CONFIRM_TYPE = "Confirm Pod Type"
FINISH = "Finish Setup"
SLIDE = "Slide Button to insert Cannula"
SLIDE_TEXT = "Slide to Insert Cannula"
# The action button's labels while the pod works, and the ones that want a tap.
WAITING = ("Pairing.", "Priming. Please wait.", "Inserting. Please wait.", "Checking Insertion",
           "Pairing...", "Priming...", "Inserting...", "Checking...")
TAPPABLE = ("Pair pod.", "Pair Pod", "Pod paired successfully. Continue.", "Cannula inserted successfully. Continue.",
            "Continue")
NO_O5_DATA = "download a certificate"
# Buttons outside the action button, in the order they are looked for: an alert's before the screen's under it.
PLAIN_BUTTONS = ("Confirm", "Yes", "Next", "Continue")
SLIDE_FROM, SLIDE_TO = 0.12, 0.94      # of the screen's width: the thumb's centre, and past the track's right end


def _shown(drv: Driver, text: str) -> UINode | None:
    hits = [n for n in drv.find(text, exact=True) if n.w > 0 and n.h > 0]
    return hits[-1] if hits else None       # the lowest: a button, not the navigation title of the same name


def slide(drv: Driver, node: UINode) -> None:
    """Drags a slide button's thumb from the left end of its track to the right end, at `node`'s height."""
    w, _ = drv.screen_size()
    y = node.center[1]
    drv.drag(int(w * SLIDE_FROM), y, int(w * SLIDE_TO), y, hold=0.3, duration=1.0)


def setup_step(drv: Driver, mode: str, slides: int = 0) -> str:
    """One look at OmnipodKit's setup and at most one action. Returns what it did: "finish" once Finish Setup was
    tapped, "wait" while the pod works, "" when no setup screen is recognised, else the label it acted on."""
    if (n := _shown(drv, FINISH)):
        drv.tap(*n.center)
        return "finish"
    if (n := _shown(drv, ACTION)):
        label = n.label or n.value
        if label in WAITING:
            return "wait"
        if label in (SLIDE, SLIDE_TEXT):
            # a drag that did not take is tried once more as a plain swipe along the track
            if slides % 2 == 0:
                slide(drv, n)
            else:
                w, _ = drv.screen_size()
                drv.swipe(int(w * SLIDE_FROM), n.center[1], int(w * SLIDE_TO), n.center[1], duration=0.8)
            return SLIDE
        if label in TAPPABLE:
            drv.tap(*n.center)
            return label
        raise HarnessError(f"the pod's setup stopped with: {label or '(an unlabelled action button)'}")
    if (n := _shown(drv, CONFIRM_TYPE)):
        row = POD_TYPE_ROWS[mode]
        drv.tap_text(row, exact=True, ocr_fallback=False)
        time.sleep(0.8)
        drv.tap(*n.center)
        return f"{row}, {CONFIRM_TYPE}"
    if mode == "o5" and drv.find(NO_O5_DATA):
        raise HarnessError("the app has no Omnipod 5 registration data (it offers to download a certificate, which "
                           "the Simulator cannot): build it with --pump pod-o5, which compiles pod's O5Data.swift "
                           "into OmnipodKit")
    for text in PLAIN_BUTTONS:
        if (n := _shown(drv, text)):
            drv.tap(*n.center)
            return text
    return ""


def add_pod(drv: Driver, run: Run | None, F, mode: str = "dash", *, timeout: float = 360, via_settings: bool = False) -> dict:
    """Pairs the running simulated pod in the app (`F`, its flows module), from the pump picker to Finish Setup,
    and returns the pod's status once it is delivering. The pod itself is the judge: the setup has finished when the
    pod says it is paired and running."""
    from .. import pod as P
    if mode not in POD_TYPE_ROWS:
        raise HarnessError(f"unknown pod type {mode!r} ({' | '.join(POD_TYPE_ROWS)})")
    before = P.status()
    if before.get("paired"):
        raise HarnessError("the pod is already paired; `th pod new` gives the app a new one to pair")
    F.settle(drv, run)
    F.open_pump_picker(drv, run, via_settings=via_settings)
    for row in F.OMNIPOD_ROWS:
        try:
            drv.tap_text(row, exact=True, ocr_fallback=False)
            break
        except LookupError:
            continue
    else:
        F._tap_picker_row(drv, "Omnipod")
    time.sleep(2.5)
    F.step(run, drv, "pod-setup", f"OmnipodKit's setup, after choosing Omnipod in the pump picker ({POD_TYPE_ROWS[mode]})")
    deadline = time.time() + timeout
    idle, slides, last = 0, 0, ""
    while time.time() < deadline:
        did = setup_step(drv, mode, slides)
        if did == "finish":
            F.step(run, drv, "pod-setup-complete", "Setup Complete: Finish Setup tapped")
            break
        if did == "wait":
            idle = 0
            time.sleep(3)
            continue
        if not did:
            idle += 1
            # with no setup screen left, the pod says whether that is because it is done
            if idle >= 4 and int(P.status().get("progress") or 0) in P.PROGRESS_DONE:
                break
            if idle >= 20:
                F.step(run, drv, "pod-setup-lost", "no screen of the pod's setup recognised")
                raise HarnessError("lost track of the pod's setup: none of its screens for a minute; see the run's "
                                   "screenshots and `th pod status`")
            time.sleep(3)
            continue
        idle = 0
        if did == SLIDE:
            slides += 1
            if slides > 4:
                raise HarnessError("the Insert Cannula slide button did not take four drags; slide it by hand: "
                                   "`th drag X1 Y X2 Y` along its track")
        if did != last:
            log(f"pod setup: {did}")
            F.step(run, drv, "pod-" + "".join(c if c.isalnum() else "-" for c in did.lower()).strip("-")[:40],
                   f"pod setup: {did}", pause=1.2)
        last = did
        time.sleep(1.5)
    else:
        F.step(run, drv, "pod-setup-timeout", f"the pod's setup did not finish in {timeout:g} s")
        raise HarnessError(f"the pod's setup did not finish in {timeout:g} s; the pod: " + "; ".join(P.summary()))
    status = P.wait_until_running(timeout=30)
    if not status:
        raise HarnessError("the app's setup ended but the pod is not running: " + "; ".join(P.summary()))
    time.sleep(1.5)
    F.reset_to_home(drv, run)
    return status
