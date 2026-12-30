"""Trio's Nightscout screens: connect it to the harness's Nightscout (harness/nightscout.py) and turn uploading on, and
show Nightscout's own page in the simulator's Safari. Heuristics, as the other flows are: prefer `th shot` +
`th tap-text` when the screen does not fit.

Facts (nightscout/Trio dev, Trio/Sources/Modules/NightscoutConfig; https://triodocs.org, Settings > Services > Nightscout):
  * Settings > Services > Nightscout lists Connect (accessibility value "connected" / "not connected"), Upload and Fetch.
  * Connect: a text field "URL", a secure field "API secret", then the button "Connect to Nightscout", whose text is
    also the section's header. A URL that does not begin with https:// gives "Invalid URL". Connecting posts a "Trio
    connected" note to /api/v1/treatments.json; then the screen says "Connected!" and the button is "Disconnect and
    Remove". A refusal shows "Error: ...".
  * Upload: the switches "Allow Uploading to Nightscout" (off by default; turning it on uploads the profile at once) and
    "Upload Glucose". The profile needs saved therapy settings (trio.py, preseed_therapy_settings). Readings already in Trio go up with the next one that arrives, up to a day back.
"""
from __future__ import annotations

import time

from ..driver import Driver, UINode
from ..report import Run
from ..util import HarnessError, log
from . import tandemkit as TK
from . import trio as F

CONNECT = "Connect to Nightscout"
DISCONNECT = "Disconnect and Remove"
SWITCHES = ("Allow Uploading to Nightscout", "Upload Glucose")
TAPS = 4                    # how often a tap that changes nothing is tried
CONNECT_TIMEOUT = 75        # Trio gives a request 60 s


def _on_screen(drv: Driver, text: str, role: str | None = None) -> UINode | None:
    """The element labelled exactly `text`, clear of the tab bar; else one whose label begins with it and a comma, as
    a row that combines its parts has."""
    _, h = drv.screen_size()
    nodes = [n for n in drv.find(text) if n.w > 0 and n.h > 0 and 0 < n.center[1] < h * 0.92
             and (role is None or role.lower() in n.role.lower())]
    for match in (lambda n: text in (n.label, n.identifier), lambda n: n.label.startswith(text + ",")):
        if hits := [n for n in nodes if match(n)]:
            return hits[-1]
    return None


def _comes(there, looks: int = 2) -> bool:
    for _ in range(looks):
        time.sleep(1.5)
        if there():
            return True
    return False


def _tap_row(drv: Driver, run: Run | None, text: str, then: str, *, scrolls: int = 5) -> None:
    """Opens a row of a settings screen; `then` is on the screen it opens. A tap is sometimes lost (CI runs
    52595958067 and 52602491045), so it is repeated while the row is there and that screen is not."""
    for i in range(scrolls + 1):
        if node := _on_screen(drv, text):
            for _ in range(TAPS):
                drv.tap(*node.center)
                # looked at twice before another tap: one sent while the screen is still changing would land on the next
                if _comes(lambda: _on_screen(drv, then) or not _on_screen(drv, text)):
                    break
                log(f"the tap on {text!r} opened nothing; trying again")
                node = _on_screen(drv, text) or node
            else:
                raise HarnessError(f"{TAPS} taps on {text!r} did not open its screen")
            F.step(run, drv, f"nightscout-{text.lower().replace(' ', '-')}", f"after tapping '{text}'")
            return
        if i < scrolls:
            drv.scroll("down", 0.35)
            time.sleep(0.8)
    raise LookupError(f"{text!r} is not on this screen")


def open_nightscout_settings(drv: Driver, run: Run | None = None) -> None:
    """Settings > Services > Nightscout, from any screen of the app."""
    F.reset_to_home(drv, run)
    F.open_settings(drv)
    _tap_row(drv, run, "Services", "Nightscout")
    _tap_row(drv, run, "Nightscout", "Fetch")


def _field(drv: Driver, *, secure: bool) -> UINode:
    """The URL field, or the API secret's."""
    for n in drv.ui_tree():
        role = n.role.lower().replace("xcuielementtype", "")
        if role == ("securetextfield" if secure else "textfield") and n.w > 0 and n.h > 0:
            return n
    raise LookupError(f"the {'API secret' if secure else 'URL'} field is not on the screen")


def _fill(drv: Driver, text: str, *, secure: bool) -> None:
    placeholder = "API secret" if secure else "URL"
    node = _field(drv, secure=secure)
    x, y = node.x + int(node.w * 0.9), node.center[1]       # at the end of what it holds
    drv.tap(x, y)
    time.sleep(1.0)
    if node.value and node.value != placeholder:
        drv.type_text("\b" * len(node.value))
    drv.type_text(text)
    time.sleep(0.8)


def _back(drv: Driver) -> None:
    """One screen back: the button at the top left, whatever its label (the previous screen's title)."""
    w, h = drv.screen_size()
    nodes = [n for n in drv.find("Back", exact=True) if n.w > 0 and n.center[1] < h * 0.15]
    drv.tap(*(nodes[0].center if nodes else (int(w * 0.08), int(h * 0.085))))


def _leave_connect(drv: Driver) -> None:
    """From the Connect screen back to Nightscout's. A notification's banner ("Low Glucose Soon") lies over the back
    button for some seconds and takes the tap, so tap again until the screen has changed."""
    for _ in range(6):
        _back(drv)
        if _comes(lambda: not _on_screen(drv, DISCONNECT)):
            return
        log("still on the Connect screen (a notification over the back button?); trying again")
    raise HarnessError("the back button does not leave Trio's Nightscout Connect screen")


def _enter(drv: Driver, run: Run | None, url: str, secret: str) -> None:
    """Fill in the Connect screen and press its button."""
    _fill(drv, url, secure=False)
    typed = _field(drv, secure=False).value
    if typed != url:
        log(f"the URL field holds {typed!r}; typing it again")
        _fill(drv, url, secure=False)
        if (typed := _field(drv, secure=False).value) != url:
            raise HarnessError(f"Trio's URL field holds {typed!r}, not {url!r}")
    _fill(drv, secret, secure=True)
    drv.key("return")       # puts the keyboard away
    time.sleep(1.0)
    F.step(run, drv, "nightscout-credentials", "Nightscout URL and API secret entered")
    button = _on_screen(drv, CONNECT, role="button")
    if not button:
        raise LookupError(f"the {CONNECT!r} button is not on the screen")
    drv.tap(*button.center)


def _wait_connected(drv: Driver) -> None:
    deadline, again = time.time() + CONNECT_TIMEOUT, time.time() + 10
    while time.time() < deadline:
        if _on_screen(drv, DISCONNECT):
            return
        if time.time() > again and (button := _on_screen(drv, CONNECT, role="button")):
            log(f"{CONNECT!r} is still offered; tapping it again")
            drv.tap(*button.center)
            again = time.time() + 20
        for bad in ("Error:", "Invalid URL"):
            if nodes := drv.find(bad):
                raise HarnessError(f"Trio did not connect to Nightscout: {nodes[0].label or nodes[0].value}")
        time.sleep(1.5)
    raise HarnessError(f"Trio did not connect to Nightscout in {CONNECT_TIMEOUT} s")


def _go_home(drv: Driver, run: Run | None) -> None:
    """The home screen. trio.py's at_home goes by the tab bar, which the Upload screen has too, so its tab is tapped
    until that screen has gone."""
    F.reset_to_home(drv, run)
    for _ in range(TAPS):
        if not _on_screen(drv, SWITCHES[0]):
            return
        F.back_to_home(drv, hops=0)
        time.sleep(1.5)
    log("still on Trio's Nightscout Upload screen")


def _turn_on(drv: Driver, title: str) -> None:
    for i in range(TAPS + 1):
        point = TK._switch_point(drv, title)
        if (on := TK._is_on(drv, title, point)) or (on is None and i):      # unreadable: one tap, no more
            return
        if i < TAPS:
            log(f"turning on {title!r}: tapping {point[0]},{point[1]}" + (f" (try {i + 1})" if i else ""))
            drv.tap(*point)
            time.sleep(1.5 + i)
    raise HarnessError(f"{title!r} did not turn on (tapped {point[0]},{point[1]})")


def connect(drv: Driver, run: Run | None = None) -> dict:
    """Connects Trio to the running Nightscout and turns uploading on, then goes back to the home screen. Trio already
    connected to it is left connected. Returns the request that brought Trio's profile, the first upload."""
    from .. import nightscout as NS
    state = NS.current()
    if not state:
        raise NS._not_running()
    NS.trust(drv)
    since = time.time()
    open_nightscout_settings(drv, run)
    _tap_row(drv, run, "Connect", CONNECT)
    if _on_screen(drv, DISCONNECT) and _field(drv, secure=False).value != state["url"]:
        log("Trio is connected to another Nightscout address; disconnecting it")
        drv.tap(*_on_screen(drv, DISCONNECT).center)
        time.sleep(1.5)
    if not _on_screen(drv, DISCONNECT):
        _enter(drv, run, state["url"], NS.api_secret())
        _wait_connected(drv)
        if later := _on_screen(drv, "Not Now"):     # iOS offering to save the password
            drv.tap(*later.center)
            time.sleep(1.0)
    F.step(run, drv, "nightscout-connected", f"Trio connected to Nightscout at {state['url']}")
    _leave_connect(drv)
    _tap_row(drv, run, "Upload", SWITCHES[0])
    for title in SWITCHES:
        _turn_on(drv, title)
    F.step(run, drv, "nightscout-upload-on", " and ".join(SWITCHES) + " are on")
    profile = NS.wait_for_request("POST", "/api/v1/profile", since=since, timeout=45)
    _go_home(drv, run)
    if not profile and not NS.wait_for_request("POST", "/api/v1/", since=0, timeout=0):
        raise HarnessError("Trio is connected, but nothing it uploaded has reached Nightscout (`th nightscout requests`)")
    if not profile:
        F.step(run, drv, "nightscout-no-profile", "Trio is connected and uploading is on, but it has not uploaded its "
               "profile (`th logs trio --grep Profile` says why)")
    return profile or {}


def open_page(drv: Driver, run: Run | None, bundle_id: str, *, stay: bool = False) -> None:
    """Nightscout's web page in the simulator's Safari, as a step of the run, then the app again, where it was."""
    from .. import nightscout as NS
    state = NS.current()
    if not state:
        raise NS._not_running()
    NS.trust(drv)
    since = time.time()
    drv.open_url(state["url"])
    # the page draws its chart once it has the data, over its WebSocket (or polling the same path)
    deadline = time.time() + 45
    while time.time() < deadline and not any("/socket.io/" in r.get("path", "") and r["t"] >= since for r in NS.requests()):
        time.sleep(1)
    time.sleep(8)
    F.step(run, drv, "nightscout-page", "Nightscout's web page in Safari")
    if not stay:
        drv.launch(bundle_id, terminate_first=False)        # brings the running app back, not a new start
        time.sleep(2)
