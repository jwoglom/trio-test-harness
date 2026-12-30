# Handoff: state of the Trio test harness (2026-09-19)

Written for the next agent, who will run on a **newer Mac (macOS 26)**. Everything below was learned on the
first machine (2017 Intel iMac, macOS 15.7) — read "Machine-specific notes" to know what changes.

## Goal (from the user)
Given a Trio branch or PR — or a branch of a Trio submodule such as **TandemKit** (Trio must then be on `feat/tandem`) —
build Trio, install it on the iOS Simulator and/or the user's iPhone, drive the app to test the requested functionality,
save screenshots, and deliver them as artifacts: an HTML page for the user, and PR comments/description when a PR is given.
First validation target: Trio launches and reaches the home screen on **both** targets, with the fake CGM ("Glucose Simulator")
and fake pump ("Pump Simulator") configured.

## Connection modes (2026-09-20)
`simulator`, `rooted-vnc` (jailbroken phone: TrollVNC + SSH + AppSync; verified end to end) and `iphone-usb` (any iPhone via
macOS iPhone Mirroring using phone-harness; driver written and window capture verified, pairing not completed — see
`docs/phone-setup.md`). `--target device` still works as an alias of `rooted-vnc`.

## Entry points (2026-09-20)
- `./trio-test-e2e [--mode simulator|rooted-vnc|iphone-usb] [--pr URL | --branch B] [--trio-branch B] [--cherry-pick SPEC]... [--onboarding preseed|walk] [--skip-build]
  [--no-smoke] [--comment ask|auto|never] [--artifact-url URL] [--agent|--no-agent] [--yes]` — prompts for anything missing on
  a TTY. Submodule PRs are resolved via `.gitmodules` (verified with jwoglom/TandemKit#395 → Trio feat/tandem).
- `./trio-test-harness webui` (2026-09-24): browser form with the CI workflow's options + target (rooted-vnc default, or
  simulator); runs the CI stages locally (`harness/webui.py`) and posts the PR comment only on a button press. See README "Web UI".
- Skills: `trio-test-e2e` (thin wrapper around the script) and `trio-test` (the chain), plus one skill per stage.
- `TRIO_REPO` on this machine is the user's `~/repos/Trio` (their choice); PR/branch checkouts happen there (detached HEAD,
  `git clean -fd` keeps ignored files). Elsewhere the default is `<harness>/Trio`.

## What exists
- `bin/th` CLI + `harness/` package (see README for the command list). Skills in `.claude/skills/`.
- Source selection & build: `harness/build.py` (in-place checkout, branch, PR, fork, submodule overrides, ad-hoc simulator
  signing identical to Trio CI, device signing or ad-hoc IPA). Git calls rewrite `https://github.com/` → SSH and never prompt
  (so private forks and submodules clone too).
- Simulator driver `harness/sim.py`: simctl for boot/install/launch/screenshot; **WebDriverAgent** (`harness/wda.py`,
  `th wda build|start|stop|status`, cloned into `vendor/`) for taps, typing, alerts and the accessibility tree; idb as an
  alternative if `idb_companion` exists.
- Phone driver `harness/vnc.py` + `harness/rfb.py`: TrollVNC over Wi-Fi or USB (`iproxy`). OCR fallback `harness/ocr.py`.
- Reporting `harness/report.py`: runs under `runs/`, `report.html` (self-contained), PR comment/description via `gh` with
  screenshots attached inline with `gh pr comment --attach` (gh ≥ 2.99, installed: 2.100).
- Trio flows `harness/flows/trio.py`: onboarding walk, pre-seeding the onboarding flag, add CGM/pump simulator, back-to-home,
  `th test smoke` composing them.
- `install.sh` (deps, venv, skills), `bootstrap-xcode.sh` (Xcode install helper), `harness.env.example`.

## Verified end to end on 2026-09-20 (both targets)
- **Simulator** (iPhone 17 / iOS 26.3, Xcode 26.3): build → install → launch with pre-seeded onboarding → home →
  Glucose Simulator + Pump Simulator via the home shortcuts, driven through WebDriverAgent. Report artifact published.
- **Phone** (iOS 18.6.1, rootless jailbreak): unsigned build + codesign fake-sign (every dylib incl. Trio.debug.dylib) →
  `th --target rooted-vnc install --appsync` (24 s) → `uiopen` over SSH → full onboarding via `th flow onboarding-walk`
  (OCR over VNC; the two Bluetooth alerts and one Next were tapped by hand while the OCR was being fixed) → home →
  Glucose Simulator + Pump Simulator. Crash fixes on the way: Trio.debug.dylib must be signed; Crashlytics dies with
  EXC_GUARD on the jailbroken phone, so `crashlyticsSharingEnabled=false` is pre-seeded by `th launch --preseed-onboarding`.
  Phone unlock works with `th device unlock` (keypad taps, one fast sequence — the phone re-locks within seconds).

## Verified (actually ran)
- Checkout of `feat/tandem` incl. TandemKit submodule; `--submodule TandemKit@main` override; `th build --checkout-only`.
- Simulator: create/boot (`TrioHarness`), screenshots, WDA build + start, coordinate tap, `tap-text`, `find` (fast predicate
  search with correct pixel rects), `home`.
- Phone: RFB connect + VNC auth, screenshot, Home press. `th device list` via pymobiledevice3.
- OCR: phrase search incl. white-on-blue button text on synthetic iPhone-size images; run/report HTML + markdown rendering.
- Trio submodules initialized in the user's `~/repos/Trio` (dev branch).
- **Phone, 2026-09-20 (PR jwoglom/Trio#6)**: full exploratory pass over Settings ▸ Notifications ▸ Live Activity: pickers,
  menus, help sheets, the new drag-and-drop editor (`th drag` = long-press + move: reorder, drop onto the palette to remove,
  drag up from the palette to add — all worked over TrollVNC), tap-to-add, trash buttons, persistence across re-entry, and
  the real Lock Screen Live Activity (`th device lock` twice = lock, then wake to the Lock Screen; `th device unlock` after).
  Report artifact with 35 screenshots published.
- **`th db`, 2026-10-17 (Trio on the simulator)**: `stores`/`tables`/`schema`/`query` (read-only: an UPDATE through
  `query` is refused) and `exec` (terminate → backup into the run's `db/` → transaction → run step → relaunch; a failing
  statement changes nothing and still relaunches). Under the agent's sandbox (`claude -p` with `ci/claude-sandbox.py`'s
  settings): without the app's containers `th db` sees no store (the CI agent's "outside the readable/writable paths"
  on Trio PR 1580); with them it works, and another app's container (Safari) stays unreadable.
  `blockReadsOutsideWorkingDirectories` also removes sandboxed commands' reads of /Users, so the containers need
  `allowRead` as well as `allowWrite`. Loop's store (`Model.sqlite` in the app group) is not verified yet.
- **`th oslog` / `crashes` / `files` / `perf`, 2026-10-17 (Trio on the simulator, directly and from the agent's
  sandbox through the daemon)**: `oslog --since` (`log show`, ~20 s here, minutes while the Mac is busy) shows Trio's
  debug lines once `--enable-debug` set the subsystem to persist debug; `--stream N` records them live (log's own
  `--timeout` ends it: killing xcrun left the in-simulator `log stream` running). `crashes` found a report of a
  SIGSEGV/SIGABRT sent to the app (macOS wrote it a couple of minutes later, and an external SIGABRT alone wrote none),
  `--save` stored it without the simulator's UUID or home paths and logged a step, which report.html shows; the pipeline's
  `collect_crashes` did the same. `files ls|cat` (plists as JSON, `..` refused); `perf` and `--watch --save` (perf.csv).
  `perf --leaks`: the simulator build is "not debuggable" (no get-task-allow), so leaks sees only read-only memory and
  takes minutes on this Mac. **Unverified: every phone (rooted-vnc) path** — the phone was not reachable (not on USB,
  SSH unreachable): `syslog collect` + `log show` on the archive, `crash pull`, `files` over SSH, `ps` over SSH.

- **Apple Watch (`--target watch`), 2026-10-18 (Trio dev + nightscout/Trio#1648 on this 4-core Intel MacBook, Xcode
  26.3, iOS 26.3 + watchOS 26.2 simulators)**: `TrioHarnessWatch` (Series 11 46 mm) paired with `TrioHarness`; the
  build's embedded Watch app installed straight onto the watch (installing the phone app does not install it there); the
  watch agent (`harness/watchagent`, a watchOS XCUITest runner) built in ~20 s and ran beside WebDriverAgent, each on its
  own simulator. Real WatchConnectivity between the two: the phone's glucose and IOB reached the watch, and a Watch bolus
  reached the phone. Through the agent: `tree` (full SwiftUI tree with labels), `tap`/`tap-text`, `crown` (0.05 turn =
  one 5% step of the confirmation bar; a quarter turn dialled the bolus input to 1.40 U), `home`, all also through
  `th --target watch daemon`. PR #1648's override ran end to end with max IOB 0 U: bolus 0.10 U, crown confirm, the
  phone's "Bolus blocked: … would exceed max IOB" shown on the Watch, crown again, phone log `User confirmed bolus from
  watch past safety checks: ["max_iob"]` and `Enacted bolus via APS Manager: 0.1U`.
  `trio-test-e2e --mode simulator --in-place ~/repos/Trio --skip-build --watch` ran clean from a fresh install: Watch
  app installed, launched before the phone app, `watch-home` and `watch-with-data` steps (glucose and IOB on the watch).
  Learned: launch the Watch app before the phone app (the phone session logged isReachable false until Trio was
  relaunched); a List row's button takes taps only on its icon or text, so `WatchDriver.tap_text` aims at those; the
  Watch app's own log file is not on the watch's disk until it flushes, and reaches the phone's `th logs watch` then.
  **Watch settings, 2026-10-18**: wrist and crown side are `com.apple.nano` `wornOnRightArm` / `invertUI` (each on its
  own: wrist right when the first is true, crown left when the second is), text size UIKit's
  `UIPreferredContentSizeCategoryName` (`simctl ui content_size` refuses a watchOS runtime). Read back through the agent's
  `device` call (WatchKit's `wristLocation`, `crownOrientation`, `screenBounds`): apps read them at launch, a running
  process keeps the old values, so `th watch settings` relaunches the Watch app; the simulator never restarts. Seen in
  Trio: wrist right turns the bolus confirmation's crown arrow counterclockwise; crown left moves the page dots left;
  the largest accessibility size grows "Bolus" from 87×41 to 111×55 px.
  **Device scope classifier, 2026-10-18**: Haiku through `claude -p` (~10 s) answered phone+watch for #1648 and phone for
  #1642 (Glycemia Risk Index), #1644 (Live Activity colour) and jwoglom/TandemKit#601, each with a sensible reason.
  **Watch pairing: one phone per watch model (2026-10-19).** A phone simulator that has been paired again (a second
  watch, `pair_activate`, `unpair`) or erased stops linking Watch apps to their iPhone apps: its wcd still sees the
  Watch app on the watch (`enumerateLocallyAvailableApplications…`) but logs `iOSApplicationsWithWatchAppInstalled:
  {()}`, so Trio's `WCSession.isWatchAppInstalled` is false and it never sends the watch anything (`Skipping
  setupWatchState`), while simctl shows the pair active and connected and the watch side reports the phone reachable.
  Nothing short of a new phone simulator brought it back: restarting the phone's wcd/nanoregistryd/IDS, rebooting
  either side, removing the other pair, erasing the phone, then both, then pairing afresh (the 40 mm and then the
  46 mm watch), waiting for pairedsyncd's initial sync (Complete) and an hour of relaunches. A never-used phone and
  watch, paired while shut down, phone booted first, Trio installed on the phone and then its Watch app on the watch,
  linked on the first launch (`iOSApplicationsWithWatchAppInstalled: {( "org.nightscout..trio" )}`, `isReachable:
  true`). So `ensure_pair` gives each watch model its own phone, `TrioHarness (<model>)` with `TrioHarnessWatch
  (<model>)`, paired once at creation, and makes it the phone every command drives (`runs/.tmp/sim-udid.txt`, read by
  `xcode.ensure_simulator`, `SimulatorDriver.udid` and WebDriverAgent, which moves with it). `th sim erase` refuses a
  paired phone; `th watch pair --recreate` makes both anew. Switching model is switching phone, so a model's Trio has
  its own data. The phone app goes on before its Watch app everywhere (pipeline, `th watch pair`). The model is chosen
  when a watch starts (`--watch-model`, `th watch pair --model`), which shuts the pair in use down; `boot_simulator`
  shuts down any other booted harness iPhone or watch, so one of each runs. Defaults: `--devices phone` in the CLI, CI
  and the web UI; auto classifies every PR of the run (app, submodule, other submodule PRs, cherry-picks), for Loop too,
  where a phone+watch answer runs phone-only.
  Two more on a paired phone: uninstalling the phone app also deletes its Watch app, and that deletion reached the watch
  ~14 s later, 3 s after the pipeline had reinstalled the Watch app, which then vanished; the pipeline now uninstalls the
  Watch app first, and `WatchDriver.install` checks ~10 s later and installs again. And watchOS returns to the clock
  after 2 minutes without a touch, so a later screenshot showed the watch face: the driver brings the launched Watch app
  back before each screenshot, tap, crown turn or tree read, unless `home` put the clock there. Verified 2026-10-19 on
  the new pair: `trio-test-e2e --watch` clean (fresh reinstall, CGM + pump, `watch-with-data` with the phone's glucose)
  and #1648's override flow through the CLI.
  Also found: `XCUIApplication.launch()` failing on a just-erased watch fails the agent's test and so ends the agent;
  the harness now launches with simctl (which starts a watch app suspended) and brings it forward with `activate`.
  **Unverified**: the CI workflow's `watch` input and the agent using the watch from inside the sandbox (the socket is
  allowed and the daemon path works unsandboxed); the web UI has no watch option yet.
  **The link dropping mid-run, 2026-11-30 (`harness/watchlink.py`).** A CI run of Trio PR #1648 lost the link in the
  middle of the agent's steps, with nothing touching the pairing: Trio's log went from working to `Watch reachable:
  false`, then `Watch session activated, state 2, reachable: false` and `Watch state skipped: no watch paired or app not
  installed` (the issue above), the watch's requests still arrived and the replies were dropped (`Watch not reachable,
  acknowledgment not sent`); the agent spent 6 minutes relaunching, and the report still read "Works as expected". Its
  artifact had no system logs, so the cause is unknown. Every run with the watch now saves the evidence into the run's
  `watch-link/`: CI's "Watch link evidence" step and the web UI's job, after the agent whatever it did (a timeout
  too); `th watch evidence --run DIR` by hand.
  - `link.json`: the detection (state, `lost_at`, `last_ok`, the reason, the evidence lines) and every event it read.
    **Start here**, then the logs around `lost_at`.
  - `phone-system.log`, `watch-system.log`: each simulator's system log over the run: wcd (WatchConnectivity's
    daemon: `iOSApplicationsWithWatchAppInstalled: {()}` is the phone no longer linking the Watch app), ids_simd (the
    simulators' IDS stand-in, which carries the messages and knows the pairing: "not the actively paired device",
    "Delivery is suspended"), nanoregistryd (the pairing registry), on the phone also appconduitd (which Watch apps the
    watch has), pairedsyncd and nanoappregistryd; the subsystem com.apple.wcd in any process; the app's watch
    categories (Loop's WatchDataManager lines are only here).
  - `pair-start.json` (saved by `trio-test-e2e` at launch), `pair-end.json`: `simctl list pairs` state and whether each
    app is installed, without identifiers.
  - `app-watch-session.log`: Trio's own `[Watch]` lines and the Watch app's `[Watch/…]` lines over the run.
  All are redacted (the pair's UDIDs and names become `<phone-udid>`, `<watch>`, …; other UUIDs `<uuid-N>`; e-mail
  addresses, tokens, blobs, home folders, the Mac's name) and capped at 2 MB each, keeping the part around the drop. A
  lost link is a `watch-link-lost` step and run.json's `watch_link`, and report.html, the PR comment and the job
  summary show an "Environment problem" box apart from the verdict, whose label then says it covers only what ran.
  The agent checks the link with `th watch status` (its `link:` line) or `th watch link`, records it once (`--record`),
  marks the watch steps it could not do (`--blocked`) and goes on with the phone (`ci/agent-watch.md`). Detection reads
  Trio's lines (both wordings), wcd's line, and the pair and install state; Loop logs nothing about its session, so for
  Loop it is wcd and the pair only. Lost (or never) needs a "gone": the phone's WCSession reporting isPaired or
  isWatchAppInstalled false (Trio's lines whose guard is only those), wcd's empty app list, or the pair or Watch app
  gone. Reachability false, dropped replies (`sendAcknowledgment`'s guard is isReachable alone; #1648 itself changes
  that path) and older Trio's "Skipping setupWatchState - No Watch is paired or app not installed" (its guard also has
  isReachable) are only downs: shown as evidence, never a lost link by themselves. `TRIO_PATTERNS` names the guard
  behind each line. The process names come from the simulator runtimes' launchd plists
  (`System/Library/LaunchDaemons`, and on the phone `NanoLaunchDaemons`) and wcd's binary. **Unverified on a real
  run**: the subsystem com.apple.wcd (read from WatchConnectivity's strings), how wcd words `isPaired`, how long `log
  show` takes on the workers, and whether `simctl get_app_container` works from the agent's sandbox (it reads as
  unknown, not as a missing app, when it does not). Only unit tests with log lines and stubbed simulators so far.

- **Daemon sockets, 2026-10-19**: the CI job's watch daemon failed with `OSError: AF_UNIX path too long`: macOS caps a
  socket path at 104 bytes and `runs/.tmp/daemon-watch.sock` under the runner's checkout came to 104 (the sim's, two
  shorter, fit). Sockets now live in `/private/tmp/th-<hash of the checkout>/<target>.sock` (`config.daemon_socket`,
  a directory of the user's own, mode 0700), and `ci/claude-sandbox.py` takes the paths from there; the agent sandbox
  may also read and write the temp folders (/tmp, $TMPDIR, $RUNNER_TEMP).

- **Loop with the watch, 2026-10-19**: LoopWorkspace `feat/tandem-closed-beta` cloned into `LoopWorkspace/` (771 MB with
  submodules) and built for the simulator in ~45 min on this Mac, first try. `trio-test-e2e --app loop --devices
  phone+watch` then ran clean on the 46 mm pair: Loop and its Watch app (`<Loop>.LoopWatch`, read from the build's
  embedded Watch app) installed, the Watch app before the phone app, Apple Health's sheet, CGM + Pump Simulator, the
  CGM's sine curve, and the phone's context on the watch (loop ring, glucose, eventual glucose). Fixed on the way, the
  Loop phone flows' first run on a Mac: Loop's HUD gives "Add CGM" / "Add Pump" as the value of "CGM Status" / "Pump
  Status", and refreshes it only with a reading, so on the simulator `offers` asks Loop's saved managers
  (`Documents/CGMManagerState.plist`, `PumpManagerState.plist`); iOS 26's Health sheet has its Allow at the bottom
  (`UIA.Health.Allow.Button`) and ignores most coordinate taps, so `Driver.tap_element` taps it as an element through
  WebDriverAgent. Watch side: after a Watch app is reinstalled, the watch's wcd filed Loop's WatchKit extension under
  its own id (`…LoopWatch.watchkitextension`) instead of Loop's, so Loop's context never reached it (the first install
  was right; Trio's single-target app was never affected); `WatchDriver.install` now restarts the watch's wcd.
  Loop Watch bolus end to end, twice: Bolus, the amount by crown (0.10 and 0.15 U), **Bolus**, then "Turn Digital
  Crown to bolus" confirmed by one full turn at one turn a second (`crown 1.0 --velocity 1`): the flow closed and Loop's
  log shows the Mock pump's bolus in progress at that amount and `enactBolus succeeded`. Smaller or slower turns move
  nothing visible there (Loop scales the confirmation by 4 at low sensitivity), which first read as a focus problem.
  Agent fixes found on the way: its heartbeat file was replaced by a remove and a move, so the harness could read the
  agent as stopped in between (now one rename(2)), and it was written only between commands, so a slow action looked
  like a dead agent (now its own thread). `home` through the agent verified here too (it was listed as verified on
  2026-10-18 without having run).

## Tandem pump on faketandem (`--pump faketandem`, 2026-10-25)
The app's TandemKit built on its virtual pump (`TANDEMKIT_VIRTUAL_PUMP`), against faketandem, a Tandem Mobi emulator
(README "Tandem pump on faketandem"; `harness/faketandem.py`). It has two setups: `preseed` starts the app paired,
and `walk` leaves the pump for the agent to add, following `ci/agent-faketandem-walk.md`. `--pump-scenario` gives the
pump hours of use first, through faketandem's scenarios (jwoglom/faketandem branch `claude/beautiful-dirac-aoq7i7`
until merged: pass `--faketandem-ref` until then).
- 2026-10-30: seven more presets (`pump-boluses`, `app-doses`, `suspended-now`, `stopped-boluses`, `control-iq`,
  `pump-profile-differs`, `day-of-use`; README table), on jwoglom/faketandem branch `ccr-94a0e62d-5vkr9t` until merged,
  and `pump_scenario` is a dropdown of them in the web UI and the e2e workflow (`SCENARIOS` in `harness/faketandem.py`,
  which the workflow's option list mirrors). Verified with faketandem's own tests and by starting the binary with each;
  **not yet run against the app**: none of the new presets has been through a `trio-test-e2e` run.
- 2026-11-21: seventeen presets of pump resets and clock changes in the pump's history (`HISTORY_SCENARIOS` in
  `harness/faketandem.py`; README table): `out-of-shelf-mode`, `pump-reset`, `reboot-kept-clock`, `clock-set-back`
  (faketandem #60) and thirteen more `clock-*` (faketandem #61; both on its `main`), covering small and large, recorded and unrecorded changes. They replace the unmerged
  `claude/clock-change-scenarios` branches of both repos, whose `clock_change` event faketandem #60 superseded; its
  DST, travel, 73-hour and jump presets were ported, and its resets and `shelf-mode-wake` are `pump-reset` and
  `out-of-shelf-mode`. `trio-test-e2e` warns when one runs with `--pump-setup preseed`, which reports none of the
  pump's past. Verified with faketandem's tests; **not yet run against the app**.
- 2026-11-21: several pump scenarios in one run (`harness/rounds.py`, README "Several scenarios in one run"):
  `--pump-scenario a,b,c` or `auto` (`harness/scenarioscope.py`). One build; each scenario a round from a new
  faketandem and a reinstalled app; one agent pass per round in CI (`pump_scenarios`, the agent step's loop) and the
  web UI (`run_job`), with `th rounds next` between them, outside the sandbox. Verified on Linux: unit tests
  (`tests/test_rounds.py`, `rounds next` with the stages stubbed), and faketandem started, saved into a round's folder
  and restarted on the next scenario with the same binary.
  **Verified on the macOS workers, 2026-11-22** (CI run 44962418286, jwoglom/TandemKit#673, `pump_scenario: auto`,
  walk): `auto` picked recent-doses, pump-reset, out-of-shelf-mode and clock-73h-ahead; `rounds next` reinstalled and
  relaunched between them (about 50 s each) and four agent passes ran in 31 minutes. Its PR comment showed what this
  fixed: two passes never ran `run finish` (they had been told only to end their session), the last recapped all
  four (it had been told to sum up), the verdicts were joined into one paragraph, and the screenshot review's JSON
  failed on a quoted alert name. The web UI loop is still untested there.
- Verified on Linux, without a simulator: building faketandem from a checkout, starting it for either setup with a
  scenario, `th faketandem status|history|pairing|api|stop --save`, and the seeded `PumpManagerState.plist` (the key
  faketandem holds, its peripheral id) and basal profile.
- **Verified on the macOS workers, 2026-10-25** (Trio `feat/tandem-closed-beta` + jwoglom/TandemKit#609, scenario
  `recent-doses`, faketandem from source with Go via `actions/setup-go`): the virtual-pump build (the TSan-free scheme
  copy, `-virtualpump` DerivedData; build to launch in about 7 minutes). `walk` (run 40223372300): the agent added Tandem
  from Trio's pump picker, went through insulin type and sounds, saw "Found the Tandem Mobi 123" at the double-press
  step, ran `faketandem pairing PairStep2`, entered 123456 and paired. It then loaded the history on #609's Load Pump
  History screen. Trio's treatments list carried the pump's four boluses (the stopped one at 1.2 U delivered) and its
  two temp rates as reconciled basal, and Trio's IOB went from 0 to 2.88 U on its next determination (8.2 U of
  boluses). The pump showed 3.1 U under its own model. `preseed` (run 40223375850): the seeded driver authenticated
  with faketandem during the smoke stage, and Trio's pump screen showed the Tandem Mobi with faketandem's battery,
  cartridge and 0.85 U/hr. The agent reached faketandem through the sim daemon in both runs.
- A bolus from Trio in that run stopped at "Enter iPhone Passcode": with no enrolled face, Trio's
  `.deviceOwnerAuthentication` falls back to a passcode the simulator never takes. `trio-test-e2e` now enrolls a face
  at launch, and `th faceid match` answers the prompt. Verified in runs 40227024386 (`preseed`) and 40227028882
  (`walk`): Trio's 0.5 U bolus asked for Face ID, `faceid match` answered it, the home screen showed "Bolusing 0.2 of
  0.5 U", faketandem recorded the bolus delivered in full, and Trio finalized it at 0.5 U.
- What the `walk` run 40227028882 found in TandemKit#609, and what came of it:
  - The pump's 15-minute suspend in `recent-doses` did not reach Trio: the setup load reported boluses and basal
    corrections but none of the pump's suspends and resumes from before pairing. TandemKit's
    `DeliveryTransitionLedger` now reports them from the load's window on (`historySince`, on jwoglom/TandemKit
    `claude/beautiful-dirac-aoq7i7`). Verified in run 40232151326 (#609 with that commit cherry-picked through
    `submodule_cherry_pick`): Trio's treatments list PumpSuspend and PumpResume at the pump's times, with no basal
    inside the suspend, alongside the four boluses and the basal corrections.
  - Delete Pump, pair again and Load: Trio's own 0.5 U bolus came back from the pump's history under another
    identifier and was stored twice. Fixed on TandemKit#609 (see below).
  - A setup started from Settings ▸ Devices ends on the pump's settings rather than Setup Complete, whichever button
    the Load Pump History step was given: Trio's pump screen swaps to the settings as soon as the manager is handed
    over, which TandemKit does before Setup Complete. From the home screen's "Add pump", Setup Complete shows.
  - The Load step's progress screen was never on screen: the driver had read the whole log right after pairing, and a
    delay on `HistoryLogRequest` never fired. `ci/agent-faketandem.md` now says to delay `HistoryLogStatusRequest`;
    with 8 s on it, run 40232151326 screenshotted the progress screen at 99% before Setup Complete.
- In the first runs, `docs search` from the agent's sandbox failed with IncompleteRead on triodocs.org's search index
  (not faketandem's doing). `harness/triodocs.py` now asks for gzip, completes a cut-short body with Range requests
  (checked against a local server that cuts responses) and falls back to fetching through the harness daemon. Verified
  from the sandbox in run 40232151326: `docs search "pump settings"` found Settings ▸ Devices ▸ Insulin Pump.
- TandemKit#609's delete-and-re-pair fix. Run 40263901771 tested a first version at `047b40f`, which kept an archive of what
  the deleted manager reported; it was reverted for identity-keyed reporting (every dose under an id the pump assigns, so a
  second manager reports the same rows under the same ids). Run 40279063228 tested that at `14ba66c`: Trio set up the pump
  and loaded history, bolused 0.5 U, suspended and resumed, deleted the pump and set it up again with the load; Trio's 19
  stored pump events were unchanged although the second setup re-reported them all. It also found Trio's sheet left blank
  after the first Delete Pump (TandemKit `80c7bee` fixes it) and the deleted pump back after a relaunch (Trio keeps its saved
  pump manager; TandemKit's `TrioPumpDeletionTests` pins that). Run 40258291563 before them lost the simulator's display:
  its agent shut the simulator down to free a hung WebDriverAgent, and from the sandbox the display never came back.
  `ci/agent-prompt*.md` now forbid that.
- Recovering a hung WebDriverAgent from the sandbox. Run 42516563364 (TandemKit#640) lost taps on :8100 partway through,
  and the recovery `ci/agent-prompt*.md` gave, `wda stop` + `wda start`, could not work in CI: those ran in the sandbox,
  which reaches neither the runner nor its port, and `wda start` crashed at `UDID_FILE.write_text` because
  `RemoteDriver.__getattr__` turned the `udid` property into a function. `th wda start|stop|restart|status` now go through
  the daemon, the daemon's retry calls `SimulatorDriver.recover()` (restarts a runner that stopped answering), and
  `wda.start` clears a hung runner still holding the port.
- Why it hung: in 42516563364 and in 42516779754 (TandemKit#644) the agent ran `scroll down --amount 600` (and 1200),
  taking the amount for pixels; it is a fraction of the screen, so WebDriverAgent dragged hundreds of screens past the
  top. That drag ran for minutes, every request after it queued behind it, and /status still answered, so the recovery
  above never restarted the runner. Now `--amount` above 1 is pixels (from 50), a scroll stays on the screen (several
  swipes past 70% of it), and the simulator moves a swipe's points onto the screen. It first refused a tap or swipe
  off the screen, which failed 42534932220's smoke stage: `tap_text` taps a sheet's row whose centre is just below
  the screen, which WebDriverAgent scrolls in, so taps are left alone. A request gets 30 s
  (`wda.REQUEST_TIMEOUT`), and one that times out restarts the runner (`recover(error)`); a timed-out tap or swipe is
  reported and not repeated, since it may have reached the app. In 42516779754 the agent also stopped the daemon and
  started one inside the sandbox, which lost faketandem's port and screenshots for the rest of the run: in a job's
  agent `daemon restart` now replaces the driver inside the running daemon (`daemon.restart_driver`), and `daemon
  stop|start` and `faketandem start|stop` are refused. All of this is checked against fake drivers only.
- A failed setup step no longer ends a run. 42534932220 died on one tap in the smoke stage's Add CGM sheet:
  `run_stages` held build through smoke in one `try`, so the exception exited 1, the workflow skipped the agent
  (`if: steps.e2e.outcome == 'success'`) and the comment posted it as the PR's ❌. Now only checkout, build, install and
  `stage_launch` (simulator, faketandem, the watch, WebDriverAgent, the app's launch) end the run. `stage_home` and
  each simulated device in `stage_smoke` are best effort: a failure is a `setup-incomplete` step with a screenshot and
  an entry in run.json's `setup_problems`, the run finishes `partial` with exit 0, and `ci/agent-setup-incomplete.md`
  tells the agent what to finish (`pipeline.setup_notes`, in the workflow's and the web UI's prompt). report.html
  renders best effort and the agent's notes are optional, so neither keeps the agent from running either. Checked
  with stubbed stages only.
- The agent's prompt carries the change under test (`pipeline.pr_context`, first in its notes, in the workflow and the
  web UI): pr.md's title, links, the PR's branch and the branch it goes into, each submodule's ref and the commit
  built, and every PR's description, a second submodule PR's included (`build.pr_metadata`). Agents used to start by
  reading pr.md, which named neither branch.
- TandemKit's feature flags: `ci/agent-tandemkit-flags.md` goes into every faketandem run's agent notes, with the
  flags read from the build's TandemKit (`flows/tandemkit.py` `known_flags`), so a flag a PR adds is listed and
  `flow tandem-feature-flag` takes it. 42516779754's agent never found Manual Temp Basal Support.
- `report pr --body` and the e2e workflow's `comment_on_run`/`comment_body` (since 2026-11-29 `e2e-comment.yml`'s
  `run_id`/`body`): verified by run 40267059203, which posted a
  written comment on jwoglom/TandemKit#609 with 14 of run 40263901771's screenshots uploaded inline, and again by run
  40289321649 for run 40279063228. `comment_on_run` without `comment_body` (the comment generated from the run, as
  `post_comment` writes it) is not verified in CI yet; `report markdown --run` gives that comment for run 42442132840's
  downloaded artifact. The job always attaches `comment.md` and fails when nothing was posted,
  e.g. where the App is not installed (nightscout; run 42959085745 failed there with nothing attached).
- Not verified yet: `th faketandem seed` by hand; the web UI's pump fields; Loop with `--pump faketandem`.

- 2026-11-09: CLI ergonomics for the sandboxed job agent (mined from 57 e2e runs: 44 denied commands, 10 usage-error
  turns). Added `wait --until "<subcommand>" --matches REGEX` (`harness/waituntil.py`), `--field` on `faketandem status|api`,
  `faketandem history --type/--last/--since`, `logs --count`, `key --count`, typed `faketandem fault|clock|set|suspend|resume|
  bolus|tempbasal|log|transport` (`harness/ftcli.py`), `faketandem api` path normalisation (`fill_tubing`, case-insensitive
  `/api/settings/<Message>`, errors that list the valid modes/routes), global options before or after the subcommand,
  `sim defaults --type string|int|float|bool`; `ci/agent-faketandem.md` has the pump-side events cookbook. `tests/`
  (`python -m unittest discover -s tests`) is the repo's first test directory. **Checked against a stub faketandem and stub
  drivers only; not yet run in CI or on a Mac, and not against a real faketandem.** faketandem refuses `suspend
  --keep-temp` unless the reason is `alarm`, which the wrapper says up front. `/api/settings` case-matching relies on
  `GET /api/settings` listing every message. Follow-up: faketandem now takes `keep_temp` with occlusion too (only user is
  400), so `suspend --reason occlusion --keep-temp` goes through (bare `--keep-temp` means occlusion), and the wrappers
  gained `alert|alarm|malfunction|reminder|cgmalert raise|clear` and `cartridge ready|insert` (faketandem's alerts and
  cartridge-change API), with cookbook entries for them, the refusals and `connection.subscribed`. Stub faketandem only.

## FreeStyle Libre 3 on libre3sim (`--cgm libre3`, 2026-12-29): verified in CI on Trio
Trio's LibreLoop against LoopKit/libre3sim through ImpossiBLE injected at launch (README "FreeStyle Libre 3 on libre3sim";
`harness/libre3.py`, `harness/libre3cli.py`, `add_libre3` in `harness/flows/trio.py`, `ci/agent-libre3.md`). ImpossiBLE is
built with libre3sim's own pin and 7 patches, not g7sim's 14, so that `IMPOSSIBLE_SOCKET` can name a socket per checkout.
- Verified on the simulator (Xcode 27.0), in Actions run 52594508908 (nightscout/Trio#1925, LibreLoop 4d7fdbb, libre3sim
  4f0d4e5): the smoke stage pairs the sensor on the first attempt and Trio shows its glucose; the sensor sent 15 readings in
  15 minutes, of which the agent counted 3 forwarded and 12 throttled in LibreLoop's log, and Trio stored the 3; `glucose
  180` showed at the next forwarded reading, 5 minutes later; after `disconnect` the app was back in 0.1 s by itself and
  readings went on. The sensor's log is in the run's `libre3/`. LibreLoop's lines are not kept in the artifact (`logs device
  --save` keeps them, but LibreLoop also logs its made-up session keys there).
- The default path (`--cgm simulator`) after these changes: Actions run 52601011763 on Trio `dev` fec2b9613b set up the
  Glucose Simulator and the Pump Simulator as before, stored a new reading and ran an oref cycle; no libre3sim was started.
- Not verified: `out-of-range`, `terminate`, `new` and `start --age 0` against the app (against libre3sim or a stub only);
  the web UI's CGM option and `job run -f cgm=libre3`; `--pump faketandem` with it (allowed: TandemKit's virtual pump does
  not use CoreBluetooth, and the LibreLoop Trio `feat/tandem` pins, dbe4f9c, has the libre3sim support);
  `--devices phone+watch`; whether g7sim's later ImpossiBLE patches matter for a long session.
- Not done: Loop (refused; LoopWorkspace `feat/tandem-closed-beta` has no LibreLoop, `dev` and `feat/tandem-next-dev` do, and
  its setup would need an `add_libre3` in `harness/flows/loop.py`); the sensor beside a pod (one ImpossiBLE provider per app).

## Omnipod on the pod emulator (`--pump pod-dash|pod-o5`, 2026-11-29): nothing has run on a Mac yet
The app's OmnipodKit against LoopKit/pod, an Omnipod DASH / Omnipod 5 emulator, through ImpossiBLE injected at launch
(README "Omnipod on the pod emulator"; `harness/pod.py`, `harness/podcli.py`, `harness/flows/omnipod.py`,
`ci/agent-pod*.md`). Written in a Linux session with no Mac, from pod's README and source, g7sim's ImpossiBLE build
script, and OmnipodKit at the commit Trio dev pins (loopandlearn/OmnipodKit 6fdf0e0).
- Which apps can use it: OmnipodKit talks to a pod in the Simulator only where `OmniPumpManager.mocksPod` looks for
  ImpossiBLE's `CBSPeripheral`. Read on 2026-11-29: Trio `dev` (6fdf0e0) and LoopWorkspace `next-dev` (dc8b923) have
  it; LoopWorkspace `feat/tandem-closed-beta` (0c6d68b) and LoopKit/OmnipodKit's own branches do not. `pod.check_source`
  refuses the others before the build.
- Verified on Linux, without a simulator: `th pod start` fetching and building pod `main` (b941618) with Go, and every
  `th pod` subcommand against that real pod (`status`, `reservoir`, `age`, `alerts`, `fault`, `crash`, `ignore`,
  `hangup`, `fail-connects`, `command`, `api`, `log`, `new --mode o5`, `stop --save`); a hand-written ImpossiBLE
  client (hello + scan on `/tmp/impossible.sock`) got the pod's advertisement; the supervisor restarting a killed pod;
  `th pod o5data` (pod's `cmd/o5keypair -swift`); the pipeline's `stage_pod` and `pair_pod` with the app's side
  stubbed; `tests/test_pod.py` (the CLI against a stub pod, the supervisor around a stand-in binary, O5Data.swift's
  stay in the checkout, `flow add-pod` over a scripted screen).
- Found on the way: pod b941618 restored from the state file of a pod that was never paired reports itself paired
  (its empty `ltk` array comes back as a key), and then waits for a session instead of a pairing. The supervisor
  therefore replaces an unpaired pod that exited with a new one instead of restoring it (`pod.paired`), and
  `pod start --keep` refuses one. Worth reporting to LoopKit/pod.
- **Never run, in the order to try them on the Mac:**
  1. `th pod library`: g7sim's patches applied with `git apply` to the ImpossiBLE commit its script pins, compiled
     for arm64 and x86_64 (g7sim's own script builds arm64 alone), ad hoc signed.
  2. `th pod start`, `th --target sim launch`: that `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` loads the library into Trio
     (`th pod log` should show the app's bundle id "connected" with ImpossiBLE's version) and that Trio dev's
     OmnipodKit then stops mocking. pod's README documents exactly this for Loop on LoopWorkspace next-dev.
  3. `th flow add-pod`: every label and the screen order are from OmnipodKit's source. Least certain: Trio's picker
     row (`devicePickerItem-Omni`, else "Omnipod"); whether the action button's accessibility identifier
     (`button_next_action`) is what WebDriverAgent reports as its name, with the state in its label; the Insert Cannula
     slide button (`drag` from 12% to 94% of the screen's width with a 0.3 s hold, then a plain swipe on the second
     try); and whether Trio swaps OmnipodKit's setup for the pod's settings screen once the pump manager is created,
     as it does for TandemKit when the setup starts from Settings ▸ Devices (the flow taps that screen's "Pair Pod"
     and goes on, but has not seen it).
  4. `--pump pod-o5`: that O5Data.swift in `OmnipodKit/OmnipodKit/` is compiled without a project change (the pinned
     project lists that folder as a synchronized root group), that the app then shows "Ready to pair with an Omnipod
     5 Pod.", and the Omnipod 5 pairing itself.
  5. `trio-test-e2e --pump pod-dash` end to end, then CI ("Trio e2e (DASH)"; the job's "Stop the pod" step) and the
     web UI's two new pump options and "pod ref" field.
  6. Loop: `--app loop --branch next-dev --pump pod-dash` (the harness has only built Loop's `feat/tandem-closed-beta`).
- Not done: starting with a pod already paired without driving the UI (it would mean writing OmnipodKit's
  PumpManagerState and pod's state file to match: keys, sequence numbers, the pod's progress); g7sim as the CGM
  beside the pod (needs g7sim's `impossible-mux` on the socket); pump history scenarios (pod replays none).

## Nightscout beside the simulator (`--nightscout`, 2026-12-29)
Design and use: README "Nightscout beside the simulator". Run on GitHub Actions from the branch, Trio `dev` fec2b9613b,
arm64 workers, each with the same four checks for its agent:
- 52595958067: the four checks held, but the agent had to finish the set-up. A "Low Glucose Soon" banner took the tap at
  the back button, and no profile was uploaded because a pre-seeded onboarding leaves the therapy settings unsaved.
- 52602491045: past both of those, but the tap on "Allow Uploading to Nightscout" did nothing; the agent turned it on.
- **52608489702: passed, with nothing done by hand.** The set-up needed three taps on "Upload": taps are lost for some
  seconds after Trio connects (not known why), so the flow checks what each tap brought and repeats it. Entries,
  device status and profile equal to Trio's; 20 g of carbs in both; under `fail --status 503` a reading missing from
  Nightscout and the failure in Trio's log, and that reading there after `fail --clear`; Nightscout's page in Safari.
- 52602495222: an ordinary run without `--nightscout`, unchanged: no Node.js set up, Trio not connected, none running.

- 52613692173, a short run of the code after that: set-up unaided again (the switch took two taps), ending on the home
  screen; `entries --count` 288, as in `status`. It did not repeat the carb and failure checks.

What changed between those two: the flow goes back to the home screen (it stayed on Upload, since `trio.at_home` only looks
for the tab bar), and `--count` of a list counts everything (it stopped at 20).

Checked only on a Mac, without a simulator: `--refuse`, `--delay`, `--count` and `--for`, against the real Nightscout,
and that a download and build into an empty cache works. **Not verified**: Trio's behaviour under `--refuse` and
`--delay`; an x86_64 Mac (its mongod is pinned, never run); `--nightscout` together with faketandem, a pod, several pump
scenarios or a watch; a walked onboarding; the web UI's job with the box ticked; the per-app workflows' `nightscout`
input (the runs used "Trio e2e (simulator)" only).

Seen in Trio `dev`, cause not looked for: `ZISUPLOADEDTONS` stays 0 for glucose after a successful upload, and every
upload sends the last 24 hours again (288 readings). Carbs are marked. Keep it in mind when testing uploads.

## Dexcom G7 on g7sim (`--cgm g7`, 2026-12-30): verified in CI on Trio
Trio's G7SensorKit, in its direct mode, against LoopKit/g7sim through ImpossiBLE injected at launch (README "Dexcom G7 on
g7sim"; `harness/g7.py`, `harness/g7cli.py`, `add_g7` in `harness/flows/trio.py`, `ci/agent-g7.md`). What it shares with
the Libre 3 moved to `harness/cgmsim.py` and `harness/cgmcli.py`. A third choice of the input `cgm`; `g7sim_ref` is a key
of `build_options` and sets `TH_G7CGM_REF`, not `TH_G7SIM_REF`, which stays the source of a pod's ImpossiBLE.
- Run 52677844617, Trio `dev` 2bf8e9bc31, g7sim e3eddfd: key exchange, authentication and bond in g7sim's log; 36 readings
  backfilled at the pairing, then every one collected live as it was made; all 42 with a value in Trio's store with the
  sensor's values (the agent's comparison). `glucose 210` showed at the next reading. After 11 minutes out of range the two
  readings missed came by backfill. After a relaunch with `th launch` the app authenticated with the key it had, and after
  `forget` it paired again by itself at the next reading. The smoke stage's pairing got stuck in this run and the agent
  finished it: the accessibility tree keeps the screens behind the current one, so the first screen's button was tapped
  for ever. Since then the flow goes by the screen in front.
- Run 52687110135, the same with `--nightscout`: paired and connected unaided, the pairing in 20 s. The 33 readings with a
  value from g7sim's list are the 33 entries Nightscout held at the end, with the same values, times within 2 s.
- After the shared code moved: run 52677854294 (`--cgm libre3`) paired unaided, took a new glucose and reconnected; run
  52680248560 (`--pump pod-dash`) ended with a running pod that delivered a 1 U bolus. There the smoke stage's pairing
  stopped on a "stale element reference" from WebDriverAgent, and the agent finished it; `flow add-pod` was not changed.
- Run 52687118467, a sensor change, setup unaided: `terminate` made Trio give the sensor up (critical "Sensor Failed" alert,
  home and CGM settings say so); a `new` one paired through "Pair New Sensor" with its code typed, and its live readings
  were stored; its history overlapped the first one's and left no duplicates; one `state warmup` reading was shown as such
  and not stored, and readings went on after it. A `new --age 0` while the app held a healthy sensor was kept as its "Next
  Sensor" until "Stop Current Sensor" (g7sim is one sensor: the old one is off the air by then).
- By design, not bugs: G7SensorKit shows no trend arrow above 8 mg/dL a minute (a `glucose` step of more than 40), and
  between `forget` and the next reading the app tries to connect every second.
- Not verified: `--pump faketandem` with it (nightscout/Trio `feat/tandem` pins a G7SensorKit with the pairing, 1c6dfd5; jwoglom/Trio's an older one without it, which the check before the build refuses); the web
  UI's option and `job run -f cgm=g7`; `g7sim_ref`; `bond` (unit tests and g7sim's answers only); 15-day sensors, ONE+ and
  Stelo; the end of a lifetime by `new --age`; `--devices phone+watch` (g7sim takes a watch app for a second display).
- Not done: Loop (refused: no `add_g7` in `harness/flows/loop.py`). **The next step is a sensor and a pod together**: g7sim's
  `impossible-mux` serves one socket to the app and joins several providers behind it. It would take a stage that starts
  it on the app's socket with the sensor's and the pod's behind, `launch_env` naming the mux's, one library for both
  (g7sim's), and `cgmsim.refuse_other_provider` allowing the pair. `harness/patches/impossible-socket.patch` can go once
  g7sim has such a patch of its own (`build_impossible` then leaves it out by itself).

## `build_options`, and `--cgm libre3` with `--nightscout` (2026-12-29)
Both features need an input in Combined e2e, which had 24 of GitHub's 25. Its rarely changed settings (Xcode, simulator,
watch size, the emulators' refs) are now one JSON object, `build_options` (`harness/buildoptions.py`, README "CI"), which
leaves 21. **A caller of e2e.yml that sends `xcode`, `sim_device`, `sim_runtime`, `watch_model` or `faketandem_ref` as
inputs is refused by GitHub until it moves them there**; the eight workflows, `trio-test-ci`'s flags and `job run -f` keep
the old names.
- Run 52638781735, Trio e2e (simulator) on nightscout/Trio#1925 with `cgm: libre3` and `nightscout`: both set up unaided,
  and worked together for 50 minutes. From 00:02 to 00:39 Nightscout held one entry a minute, 30 of them marked
  `Trio-LibreLoop-1min` and none of those in Trio's own table; `fail --status 503` and the backlog after `--clear` show in
  `requests.jsonl`. It is also the first check of a per-app workflow packing its fields into `build_options` (all defaults).
- Run 52638785568, Combined e2e with `{"sim_device": "iPhone 17 Pro", "xcode": "27.0"}`: both reached every step.
  Whether the simulator was a 17 Pro is not recorded: `ensure_simulator` reuses a `TrioHarness` of the runtime whatever
  its model, and the 17's screen has the same size.
- **Not verified on GitHub**: the ref keys and `watch_model`, a non-default Xcode, and a wrong `build_options` (unit tests only).
- Seen in Trio, not the harness: "Upload Glucose" turned off comes back on at LibreLoop's next reading, because Trio
  copies the CGM driver's `shouldSyncToRemoteService` over it (`FetchGlucoseManager`, `PluginSource`).

## CI: one workflow per app and pump, and Combined e2e (2026-11-29): not yet run on GitHub
The one `workflow_dispatch` workflow with an `app` and a `pump` input gained eight beside it, each with only its
pump's inputs (README "CI"): Trio / Loop e2e (simulator | TandemKit | DASH | O5),
`<app>-e2e-<simulator|tandemkit|dash|o5>.yml`, written by `ci/workflows.py`. The job stayed in
`.github/workflows/e2e.yml`, which now has two triggers declaring the same inputs: `workflow_call`, for the eight,
which call it with `app` and `pump` fixed, and `workflow_dispatch`, as before, under the name **Combined e2e**: every
app and pump with all the parameters. The job's steps are unchanged but for `pod_ref`, an input of its own.
`comment_on_run` / `comment_body` left for `e2e-comment.yml` (`pr`, `run_id`, `app`, `body`): the same job as before,
which runs 40267059203 and 40289321649 (above) exercised under its old inputs. `trio-test-ci` picks the app's and
pump's workflow from `--app` and `--pump` and sends only that workflow's inputs; `--combined` starts e2e.yml with the
app and the pump as inputs.
- Checked here: `tests/test_workflows.py` (the eight files are what the script writes; each offers only its pump's
  inputs; every `with:` key is an input of the job, in the type it declares; e2e.yml's two triggers declare the same
  inputs with the same defaults; `trio-test-ci`'s fields are inputs of the workflow it picks) and a PyYAML parse of
  every file. No actionlint here, and nothing was dispatched.
- **To verify on GitHub, in this order.** Before the merge, Combined e2e from the branch, which works because e2e.yml
  is on the default branch already: `./trio-test-ci <PR> --combined --ref <branch>`. That runs this branch's job as
  the old workflow ran it, with nothing of the calling in the way, so it shows the job itself is intact; with `--pump
  pod-dash` it is also the first CI run of a pod. After the merge (GitHub starts only workflows whose file is on the
  default branch, so the eight cannot be tried sooner), "Trio e2e (simulator)" (`./trio-test-ci <PR>`): that a
  caller's inputs reach the called job (booleans as booleans; `agent_minutes`, a number in the caller, as the string
  the job declares for a caller, through `format()`), that `secrets: inherit` gives the job its four secrets, that the
  self-hosted runner takes a called job, and that the job's `concurrency` group, the only one (the eight set none),
  queues a second identical run. Then one TandemKit run with `pump_scenario`, and `e2e-comment.yml` on an earlier run.
- What changes for whoever starts runs: nothing for a caller of e2e.yml (same file, same inputs, plus `pod_ref`;
  it is listed as "Combined e2e" now; since 2026-12-29 some of them are keys of `build_options`, below), except that `comment_on_run` and `comment_body` are no longer inputs there.
  Runs started through one of the eight show their job as "e2e / e2e". A blank PR-or-branch input in one of the eight
  is the branch for the pump where the app's base branch is not it (`REF_DEFAULTS` in `ci/workflows.py`):
  `feat/tandem` in Trio e2e (TandemKit), `feat/tandem-next-dev` in Loop e2e (TandemKit) (both read on 2026-11-29:
  each has the TandemKit submodule), and `next-dev` in Loop e2e (DASH / O5), since Loop's base branch pins an
  OmnipodKit that mocks the pod. Combined e2e, like a local `trio-test-e2e`, has none of these: blank there is the
  harness's base branch (`dev`; Loop: `TH_LOOP_BASE_BRANCH`, `feat/tandem-closed-beta`).
- Other repos' tooling that starts these runs was not looked at (no access to it from the session that made the
  split). With Combined e2e kept, it goes on working unless it uses `comment_on_run`.

## Still unverified
- `th permissions` / `trio-test-e2e --permissions` (`harness/permissions.py`, `harness/shims/THPermissions.swift`,
  2026-12-15): grants notification and AlarmKit permission on the simulator, which a pre-seeded onboarding never asks
  for. Checked on the Mac (Actions run 49487730097, Xcode 27): the shim compiles, the harness taps "Allow" on the
  notification prompt and notifications come back authorized. AlarmKit came back "denied" with no prompt, twice: the
  iOS 27 simulator does not show AlarmKit's prompt (developer forums thread 849449; switching it on in Settings works
  there). Still unverified: the Settings fallback (`settings_switch_on`: the "Apps" row, the app's row, a switch whose
  label contains "Alarm"), written without seeing iOS 27's Settings. When it fails the log lists the labels Settings
  showed; fix `_walk_to_app_page` / `ALARM_SWITCH_TEXT` from those. Run 49494585390 found that neither
  `settings-navigation://` nor `App-prefs:` opens an app's page from `simctl openurl` (the first fails with 115), and
  that WebDriverAgent's session goes stale once the app it began on is closed (`SimulatorDriver.wda_new_session`). Developer forums thread
  806998 also reports that AlarmKit alarms do not fire on a locked simulator (iOS 26.1 and 26.2 betas).
- `th versionmock` / `th test version-check` (`harness/versionmock.py`, `harness/shims/THVersionMock.m`, 2026-11-23,
  for nightscout/Trio#1798's blacklist entries by branch and SHA): written in a Linux session with no Mac. Checked: the
  Python side with unit tests (config, CLI options, container sync, launch env, alert reading, and the scenario file's
  expectations against #1798's matching rules in `tests/test_versionmock.py`), and the shim's Objective-C syntax against
  GNUstep headers with stubs for the Apple-only APIs. Never run: compiling the shim with `xcrun clang` for either SDK,
  `DYLD_INSERT_LIBRARIES` through `simctl launch` (expected to work: simulator apps take it), whether
  `NSURLProtocol registerClass` reaches `URLSession.shared` in the app (expected), whether the Info.plist /
  `BuildDetails.plist` swizzles reach Trio's `Bundle.main.infoDictionary` and `Bundle.main.url(forResource:)` (expected:
  both are NSBundle methods), how WebDriverAgent shows the alert's message (one StaticText with the whole message is
  assumed), and all of the phone path: ElleKit/Substrate loading an ad-hoc-signed dylib from `/var/jb/...`, its filter
  plist, `sudo -n` on the phone. First thing to do on the Mac: `th versionmock build`, then `th versionmock set
  --version 0.5.0 --blacklist-entry '{"version": "0.5.0", "message": "x"}' --relaunch`, `th versionmock log` (expect a
  `loaded` and a `request` line) and `th versionmock check --expect update-required --message x`.
- `th oref` (`harness/oref.py`, 2026-11-09; first `th loop`, renamed so it is not taken for the Loop app): forces a
  Trio oref cycle with the home screen's pull-down and checks each stage from Trio's log. Checked against fake logs and
  a fake driver only: that the pull (22% to 57% of the screen down, 0.3 s press) arms Trio's 70 pt pull-to-loop on the
  simulator, and how long the AppLog.sqlite entries take to show, are not.
- Logs by name (`harness/applogs.py`, 2026-11-09): `th logs`, `th oref` and the web UI's pane ask for `trio`,
  `tandem`, `device` or `watch` and get entries; `SOURCES` maps each to what the app keeps it in. Current Trio:
  `logs/AppLog.sqlite`; the device log is Trio's `logs/DeviceLog.sqlite` or Loop's `DeviceLog/Storage.sqlite` (table
  `ZENTRY` of LoopKit's `PersistentDeviceLog`), which also holds TandemKit's lines (TandemKit 56dcb3c on), used for
  `tandem` when its file is missing. Read from synthetic stores only. On the phone a store and its WAL are mirrored
  (`_phone_store`: one `stat` probe over the shared SSH connection, scp only for what changed or was written in the
  last 3 s); the probe's `stat -c`/`stat -f` fallback and scp from the phone are untested there, as is the pane on a
  real simulator. A line read from two sources shows once (`_dedup`): a copy in another source within 2 s, by its
  text without the source's framing, is dropped; repeats within one source all show. That the device log stamps TandemKit's copy within 2 s of its file is
  inferred from the code (the copy goes through the delegate queue), not measured.
- `th tap --count N` / `Driver.multi_tap` and `th flow tandem-feature-flag[s]` (`harness/flows/tandemkit.py`, added
  2026-11-01 after CI run 41275701186 could not reach TandemKit's Feature Flags list: three `th tap` calls landed ~1.5 s
  apart, too slow for `onTapGesture(count: 3)`). Run 42538914279 (TandemKit#644) showed WDA's `/actions` triple tap
  works on the simulator (`th tap 550 1411 --count 3` revealed the list) but the flow's did not: it took the first
  `tandem_mobi` image WDA found, the settings screen's in the navigation stack below, and tapped empty space. The image
  point is now 60 pt above "No feature flags changed." unless an image node sits there; not yet re-run. Still
  unverified: the Toggle's switch point and its state (tree value; on the phone, a tinted switch in the screenshot),
  and Loop's `open_pump_settings`.
- `th report pr` against a real PR (gh --attach inline uploads; ask before posting).
- A new PR comment hides the harness's earlier ones on that PR as outdated (`report.hide_earlier_comments`), only once
  the API shows the new one posted (its URL, its author and `COMMENT_MARKER`, read up to three times): GitHub's own
  Hide (`minimizeComment`, classifier OUTDATED), their text untouched, for comments by the new one's author that carry
  the marker (in every comment posted since, which no longer ends with a visible footer) or the "Posted by
  trio-test-harness" footer the comments before it had. A failure is only logged.
  Checked against a fake gh only; whether the App's token may minimize comments in every installation is not.
- comment.md attached to every CI run (2026-11-09), "post comment" or not: the PR comment step writes it whether the
  comment is posted, refused or skipped (no PR, the App not installed), and the Comment markdown step when no comment
  was asked for, each screenshot at its user-attachments URL (`report.comment_markdown`, `write_comment_file`,
  `report comment-md`); it is uploaded unzipped. The upload token now goes to every run; only jwoglom's PRs show the
  images inline (`TH_COMMENT_INLINE_IMAGES`), elsewhere the comment keeps captions and the uploads are linked from
  comment.md alone. Checked against a fake gh and upload only.
- `th webui` with a real job: only tested with the stages stubbed (auth, validation, stage order, sandbox settings per
  target, comment gating). Unverified: the sandboxed agent on rooted-vnc (daemon socket `daemon-rooted-vnc.sock`, `device
  lock/unlock` through the daemon from inside the sandbox) and a real `report pr` from the button.
- `th webui` live phone panel (`harness/liveview.py`, noVNC 1.7.0 from jsdelivr): verified 2026-09-24 showing the real
  phone through TrollVNC in the user's browser (TrollVNC accepts noVNC's encodings and extended clipboard). Not yet
  checked: control input through noVNC, the panel's buttons, and the USB fallback when Wi-Fi refuses.
  The panel's **Expand** button (2026-11-16) makes it cover the page (not browser fullscreen): the screen at full window
  height with the controls beside it, New run / Runs / logs hidden; Collapse or Esc (outside the VNC canvas) undoes it,
  and it is remembered across reloads. Layout checked in headless Chrome only, not yet with a live phone.
  After a phone reboot the rootless jailbreak must be re-run before TrollVNC/SSH answer.
- `th test smoke` as a single command (the pieces were run individually).
- Onboarding walk fully unattended on the phone: the iOS alert "Allow" and the "Next" under a dimmed alert are now handled
  (isolated-word OCR, banded passes, alerts checked before Next) but that exact combination has not been re-run end to end.

## Loop (`--app loop`, added 2026-10-11): nothing has run on a Mac yet
Written from Loop's source (LoopKit/Loop dev, LoopOnboarding, LoopKit's MockKit) and checked offline only: argument
parsing, the generated `build/override-loop-*.xcconfig`, `prepare_source` on a LoopWorkspace clone, PR resolution (a
TandemKit or LoopKit/Loop PR finds LoopKit/LoopWorkspace `feat/tandem-closed-beta`, also from a fork's checkout), `th docs`
against LoopDocs, and `ci/inputs.py`. To verify, in order, on the simulator first (`./trio-test-e2e --app loop --mode
simulator --branch feat/tandem-closed-beta`):
- The build: `LoopWorkspace` scheme with `-xcconfig build/override-loop-sim.xcconfig` and ad hoc signing; that the app is
  `com.TRIOSIMTST.loopkit.Loop` with the app group `group.com.TRIOSIMTST.loopkit.LoopGroup` (`th sim container`), and that
  Loop's watch app and plugins build under the harness's Xcode (LoopWorkspace's own CI uses a newer one).
- Pre-seeding: that after `reset_after_install` and `preseed_simulator` Loop opens past onboarding with the mock therapy
  settings (Settings ▸ Therapy Settings), i.e. that restarting the simulator's `cfprefsd` (children of its `launchd_sim`)
  makes Loop read the plist written into the app group.
- The prompts after onboarding (notifications, Apple Health's "Turn On All" + "Allow", Bluetooth): whether WebDriverAgent's
  tree shows them, and whether `at_home`'s blocker check sees them over the home screen.
- `walk_onboarding` from a fresh install (`--onboarding walk`): the logo's position between the title and the text, and
  that a 3 s press skips onboarding.
- Adding the CGM Simulator and Pump Simulator from the HUD (and through Settings on a retry), and `give_cgm_glucose`
  (the sine-curve model written into `Documents/CGMManagerState.plist`, then a relaunch).
- The phone (`--mode rooted-vnc`): fake-signing with Loop's entitlements (`$(APP_GROUP_IDENTIFIER)`, HealthKit, Siri,
  NFC, time-sensitive notifications) under AppSync, the OCR-only home detection (chart titles; the toolbar is icons) and
  the HUD's "Add CGM" / "Add Pump" found by OCR.
- CI (`./trio-test-ci --app loop`): a LoopWorkspace clone and its submodules on the workers (no LoopWorkspace mirror is
  assumed), and the agent with `ci/agent-prompt-loop.md`.

## Earlier checklist (kept for reference; most items are now done)
0. **Install both simulator runtimes**: `th sim install-runtime` (iOS) **and** `th sim install-runtime --platform watchOS`.
   Verified on 2026-09-19: with the harness flags, `xcodebuild -resolvePackageDependencies` for Trio succeeds, and the build
   then aborts immediately with "This scheme builds an embedded Apple Watch app. watchOS 11.0 must be installed" when the
   watchOS runtime is missing. `th doctor` now checks for it.
1. **A real Trio build** (`th --target sim build`). The first Mac only had Xcode 16 (iOS 18 SDK); Trio dev uses iOS 26 APIs
   (`.glassEffect` in `Trio/Sources/Modules/Home/View/GlassChrome.swift` and `Views/GlassActionSheet.swift`, AlarmKit behind
   `canImport`), so it needs Xcode 26.x. Trio CI uses Xcode 26.2/26.5; anything 26.2+ should do. Check the xcodebuild flags in
   `harness/build.py` against `.github/workflows/unit_tests.yml` in Trio if the build fails for signing reasons.
2. `th install` + `th launch --preseed-onboarding` on the simulator, then `th flow at-home`. The pre-seed writes
   `Documents/onboardingCompleted.plist` (binary plist, root Bool true) into the app container — confirm Trio honours it.
3. The onboarding walk (`th flow onboarding-walk`) and the fake-device flows (`th flow add-cgm-sim`, `add-pump-sim`) — written
   from code reading, never run. Expect to adjust labels/timings. Facts they rely on are listed at the top of
   `harness/flows/trio.py` and in `.claude/skills/trio-ui-drive/SKILL.md`. Watch for: Bluetooth "required" view on the CGM
   screen in the simulator, iOS notification permission alert, version-check alert, the "chapter complete" interstitials.
4. `th test smoke` end to end, then `th report html` → publish as an Artifact.
5. Phone: AppSync Unified is installed (2026-09-20, see `docs/phone-setup.md`). Next: `th --target rooted-vnc build --trollstore`
   (produces the ad-hoc IPA), `th --target rooted-vnc install --appsync`, `th launch --target rooted-vnc`, walk onboarding via OCR.
6. `th report pr` against a real PR (uses `gh --attach`; ask the user before posting).

## Machine-specific notes (what to redo on the new Mac)
- Run `./install.sh` (brew: libusbmuxd, tesseract, coreutils, idb-companion if it builds; venv; skills symlinks), then
  copy `harness.env.example` → `harness.env` and recreate `.env` with `TH_VNC_HOST` (phone IP from Settings ▸ TrollVNC) and
  `TH_VNC_PASSWORD`. These are not in git.
- Xcode: on macOS 26 just install the current Xcode (App Store or `xcodes install --latest`); `bootstrap-xcode.sh`'s
  Intel/macOS-15 constraints no longer apply. The harness never needs `xcode-select`; it sets `DEVELOPER_DIR` from
  `TH_XCODE_APP` or the newest `/Applications/Xcode*.app`.
- iOS simulator runtime: `th sim install-runtime` (or Xcode ▸ Settings ▸ Components). Set `TH_SIM_DEVICE` to a model the
  runtime has (default "iPhone 16"; Trio CI uses "iPhone 17"). Trio deployment target is iOS 17.
- `th wda build` once per Xcode/runtime; `th wda start` after each simulator boot. If WDA fails with "Timed out waiting for AX
  loaded notification", run `xcrun simctl spawn <udid> defaults write com.apple.Accessibility AccessibilityEnabled -bool true`
  (and `ApplicationAccessibilityEnabled`), reboot the simulator, retry. Startup can take minutes on slow Macs.
- On Apple silicon `brew install facebook/fb/idb-companion` should work (it needs Xcode 26); the harness then also accepts idb.
- The phone must be on the same network (or USB) as the new Mac. TrollVNC only allows what the RFB client asks for; our
  client requests raw encoding, 32bpp.
- GitHub: `gh auth login` as jwoglom (repo scope). Trio origin is `git@github.com:jwoglom/Trio`; upstream `nightscout/Trio`.
  Harness git uses SSH by default; when no key is loaded in ssh-agent (seen 2026-10-06 in Claude Code shells), use
  `TH_GIT_PROTOCOL=https` / `th --git-protocol https`, which authenticates through that gh login.

## Known quirks
- **Load**: the iOS 26 simulator on this Intel iMac is heavy (Metal shader compilers, indexing). Booting it while xcodebuild
  runs pushed the load average past 300 and stalled everything, including the phone connection. Shut the simulator down
  during builds; boot it only to install/test. Never `pkill -f harness.cli` broadly — it kills a running `th build` too.
- Phone cannot reach the Mac's subnet; use `ssh -R` tunnels for phone→Mac transfers (details in phone-setup.md).
- vncdotool (Twisted) hangs against TrollVNC after auth → we use `harness/rfb.py`. Keep it.
- WDA `/source` dumps of SpringBoard report zero frames for icons; the predicate `find` path returns correct rects. Inside apps
  both work. `/source` takes ~10 s; prefer `th find`/`th tap-text`.
- `/tmp` writes were blocked in the agent sandbox; scratch files go to `runs/.tmp/` (`util.tmp_path`).
- OCR on the whole 1179×2556 screenshot takes 1–5 s per pass; passes stop at the first hit.
- The harness never writes into the Trio checkout for signing: settings (placeholder team `TRIOSIMTST` for the simulator,
  `DEV_BRANCH_WARNING_DISABLED` like CI) live in `build/override-<target>.xcconfig` and reach xcodebuild via `-xcconfig`.
  A user's own `ConfigOverride.xcconfig` is read for its team and otherwise untouched (older harness versions wrote a marked
  file into the checkout; it is removed automatically when found).
- The `--trollstore` install path exists but is irrelevant for an iOS 18 phone; the IPA it builds is what `--appsync` installs.
- **Two Claude Code sessions on one phone collide.** A second session's `trio-test-e2e` relaunched Trio mid-test and, because
  `runs/.current` is a single shared pointer, redirected the other session's screenshots into its own run. Before driving the
  phone, run `./trio-test-harness busy` and wait while it names a holder (the device lock; process lists mislead:
  an idle `claude ./trio-test-e2e ...` session is not a run); always pass `--run <dir>` to `th shot`/`run note`/`run finish` when two runs
  may exist. `Run` paths are now made absolute and step screenshots are stored run-relative (a relative `--run runs/x` used
  to log `runs/x/screenshots/…`, which the report could not find and drew as black cards).
- **Every build recompiled all of Trio** (2026-09-30 analysis of the web UI logs: 702/702 Trio files even for a byte-identical
  re-run, 7-8 min of xcodebuild on this 2-core Intel MacBook Pro). Cause: git stamps every file it writes with the current
  time, and the checkout stage rewrites unchanged files (submodule reset then override, cherry-pick re-applied); Xcode and
  the Swift driver treat the new mtime as a change and the cascade takes the whole app module with it. Fix: after the
  checkout, `stabilize_mtimes` gives every clean tracked file an mtime derived from its git blob hash (`TH_STABLE_MTIMES`,
  README "Build caching"). Not done, and probably not worth it on this disk: a DerivedData per Trio base branch, or Xcode's
  content-addressed compilation cache (`COMPILATION_CACHE_ENABLE_CACHING=YES`); the disk was at 100% during the analysis.
- SwiftUI drag & drop needs a long press before the move: use `th drag`, not `th swipe`. On the simulator `drag` maps to
  WDA's `dragfromtoforduration` (its duration is the press-hold time).

## Open questions for the user
- Whether AppSync Unified is acceptable on the phone (user said yes on 2026-09-19) and which package manager is installed.
- For PRs: comment by default; only edit the description when asked.
