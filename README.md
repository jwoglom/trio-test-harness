# trio-test-harness

Tooling + Claude Code skills to **build, install, drive and screenshot the Trio iOS app** (and **Loop**, with
`--app loop`: see [Loop](#loop---app-loop)) on either the iOS Simulator or a USB-attached iPhone, from any branch / PR /
submodule branch, and to turn the screenshots into an HTML report (claude.ai Artifact) or a GitHub PR comment.

```
./trio-test-e2e --mode simulator --pr https://github.com/nightscout/Trio/pull/1234     # Trio PR
./trio-test-e2e --mode rooted-vnc --pr https://github.com/jwoglom/TandemKit/pull/395          # submodule PR (Trio @ feat/tandem)
./trio-test-e2e --app loop --pr https://github.com/jwoglom/TandemKit/pull/395     # the same PR in Loop (LoopWorkspace)
./trio-test-e2e                                                                        # prompts for mode and PR/branch
```
`./trio-test-e2e` runs checkout → build → install → launch (onboarding pre-seeded) → home screen → Glucose Simulator +
Pump Simulator → `report.html`, writes `runs/<run>/pr.md` with the PR description and a test-plan stub, then hands off to
Claude Code (from a terminal) or to the `trio-test-e2e` skill (inside Claude) for the PR-specific testing, the report artifact
and the optional PR comment. Every stage is also a `th` command and a Claude skill:

```
th build --pr <url> --checkout-only        # trio-checkout
th --target sim build --pr <url>           # trio-build
th --target sim install --reinstall        # trio-install
th --target sim launch --preseed-onboarding  # trio-launch (or: th flow onboarding-walk)
th flow add-cgm-sim ; th flow add-pump-sim # trio-fake-devices
th shot / tap-text / type / find / tree    # trio-ui-drive
th run finish passed --summary "..." ; th report html ; th report pr <url> --artifact-url <link>   # trio-report
```

## Loop (`--app loop`)

Every stage also runs Loop, built from LoopKit/LoopWorkspace: `--app loop` on `trio-test-e2e`, `th` and `trio-test-ci`,
`app=loop` in the CI workflow, "Loop" in the web UI form, or `TH_APP=loop` in the environment or `harness.env` for a
machine that tests Loop by default. What differs between the apps is in `harness/apps.py` and `harness/flows/loop.py`:

| | Trio | Loop |
|---|---|---|
| Checkout | `TRIO_REPO`: nightscout/Trio, base `dev` | `LOOP_REPO`: LoopKit/LoopWorkspace, base `feat/tandem-closed-beta` (the branch with the TandemKit submodule) |
| Build | `Trio` scheme, `TH_DERIVED_DATA` | `LoopWorkspace` scheme, `TH_LOOP_DERIVED_DATA` (the workspaces build different forks of the same frameworks) |
| Bundle id, app group | `org.nightscout.<team>.trio`, `group.<bundle>.trio-app-group` | `com.<team>.loopkit.Loop`, `group.<bundle>Group`; `MAIN_APP_BUNDLE_IDENTIFIER` is written out, since an ad hoc build clears the `DEVELOPMENT_TEAM` Loop derives it from |
| Skip onboarding, simulator | `Documents/onboardingCompleted.plist` | the app group's preferences: `OnboardingManager.IsComplete` and LoopOnboarding's mock therapy settings, as the legacy keys Loop migrates at launch; then the simulator's `cfprefsd` is restarted |
| Skip onboarding, phone | flags over SSH | holding the welcome screen's logo for 2 s (LoopOnboarding's own skip, with the same mock settings) |
| After onboarding | the home screen (notification and alarm permission granted by `th permissions`) | prompts for notifications, Apple Health ("Turn On All", "Allow") and Bluetooth, which `walk_onboarding` answers |
| Fake devices | Glucose Simulator + Pump Simulator, from the home header | CGM Simulator + Pump Simulator, from the HUD's "Add CGM" / "Add Pump" (else Settings); a new CGM Simulator has no glucose model, so on the simulator the smoke stage gives it a sine curve |
| `th logs` | trio, tandem, device, watch | tandem, device |
| `th docs` | https://triodocs.org | LoopDocs, https://loopkit.github.io/loopdocs/ |

A PR on a LoopWorkspace submodule (TandemKit, or Loop itself, LoopKit/Loop) is found through `.gitmodules` of
`--trio-branch`, the base branch, then `feat/tandem-closed-beta`, `dev` and `main`, as for Trio:

```
./trio-test-e2e --app loop --pr https://github.com/jwoglom/TandemKit/pull/395
./trio-test-e2e --app loop --pr LoopKit/Loop#2500 --trio-branch dev
./trio-test-ci --app loop -s jwoglom/TandemKit#395
```

On the simulator a new install also empties Loop's app group container, which the simulator keeps across reinstalls
and where Loop keeps its store and settings. The Loop flows are written from Loop's source and have not yet run against a
real Loop on a Mac: `docs/HANDOFF.md` lists what to check.

## Apple Watch (`--target watch`)

The app's Watch app (Trio's, or Loop's with `--app loop`) runs on a watchOS simulator paired with the harness's iPhone
simulator, so a Watch change can be tested the way a phone change is. `trio-test-e2e --devices phone|phone+watch|auto` (`--watch` = phone+watch; CI's `devices`
and `watch_model` dropdowns, `trio-test-ci --devices … --watch-model 40mm`, the web UI's Devices field) says whether a run includes it. **phone** is the default. **auto** asks a small model
(`claude-haiku-5-5` through `claude -p`, `TH_SCOPE_MODEL`) whether the change can alter anything the watch shows or does, from every PR
of the run: the app's (Trio or LoopWorkspace), the submodule PR, other submodule PRs and cherry-picked PRs, with their
titles, descriptions and changed files (`harness/watchscope.py`, ~10 s); without Claude the changed paths decide. The
answer and its reason go into `pr.md` and `run.json`. In CI, auto needs `ANTHROPIC_API_KEY` in the build step too.
With the watch, `trio-test-e2e` does the setup on the watch model's own **phone + watch
pair**: `TrioHarness (<model>)` and `TrioHarnessWatch (<model>)` (`TH_WATCH_SIM_DEVICE`, default Apple Watch Series 11
(46mm); `TH_WATCH_SIM_RUNTIME`), created on first use and paired once, while both are shut down (`simctl pair`: Xcode ships
no pre-paired simulators). From then on that phone is the simulator every command drives. A phone simulator that is paired
again or erased stops linking Watch apps to iPhone apps, so a pair is never re-paired, and `th watch pair --recreate`
makes a broken one anew (`docs/HANDOFF.md`). It installs the build on the phone and then its embedded Watch app on the
watch, launches the Watch app **before** the phone app (Trio's phone session looks for the watch when it starts) and
screenshots it at home and once the phone's glucose reaches it. Then every primitive takes `--target watch`, plus `th --target watch crown <turns>` for the Digital
Crown. By hand: `th watch pair`, `th --target watch install`, `th watch agent start`, `th --target watch launch`,
`th launch`.

| | |
|---|---|
| Screenshots | `simctl io screenshot` of the watch (416×496 px on the 46 mm watch) |
| Taps, tree, crown, Home | the watch agent, `harness/watchagent`: a watchOS XCUITest runner (`XCUIDevice.rotateDigitalCrown`, `XCUIElement.snapshot`) run with `xcodebuild test-without-building` beside WebDriverAgent, which has no watchOS runner. Built on first use into `build/watchagent-dd`; `th watch agent build|start|stop|status` |
| Harness ↔ agent | JSON files in `runs/.tmp/watch-agent` (`cmd-<id>.json` in, `res-<id>.json` out, `alive.json` every second): a simulator process always reaches the Mac's file system, while sockets on watchOS are restricted |
| Phone ↔ watch | real WatchConnectivity between the two simulators: messages, application context and user info all arrive |
| Lock | the watch shares the simulator's device lock (`th busy`) |

Watch model and settings: the model is chosen when the watch starts, `--watch-model 40mm` or `th watch pair --model 40mm`: a size (40mm, 41mm, 42mm,
44mm, 45mm, 46mm, 49mm or ultra) picks one model per screen size Trio lays out for, or give a full model name
(`th watch model` lists both). Another size is another pair, so another phone simulator
whose Trio keeps its own data (a new one needs its fake CGM and pump); starting it shuts the pair in use down, and the
harness never boots more than one iPhone and one watch simulator of its own. The settings change on the running watch:
`--watch-wrist`, `--watch-crown`, `--watch-text-size` (or `th watch settings`). Wrist and crown
are the watch's `com.apple.nano` `wornOnRightArm` / `invertUI`, text size UIKit's preferred content size category
(`simctl ui content_size` refuses watchOS); apps read them at launch, so changing one relaunches the Watch app, never the
simulator.

The link between the two can drop in the middle of a run (docs/HANDOFF.md, "Watch pairing"): `th watch status` says
whether it holds (`link:`), `th watch link` shows the evidence, and every CI and web UI run with the watch saves the
simulators' WatchConnectivity system logs, the pair's state and the app's watch-session lines into the run's
`watch-link/` (`th watch evidence`, `harness/watchlink.py`); a lost link shows as an environment problem in the
report and the job summary, beside the verdict, which is then at most "Partly verified" if a check it blocked matters.

What the phone did with a Watch request is in `th logs trio --grep WatchManager`; the Watch app's own log reaches
`th logs watch` only when the watch flushes it to the phone (every 3 minutes or 100 entries). The Trio Watch facts the
agent relies on are in the `trio-ui-drive` skill.

## Tandem pump on faketandem (`--pump faketandem`)

To test TandemKit without a pump, the app's pump can be a Tandem Mobi emulated by
[faketandem](https://github.com/jwoglom/faketandem). This is the setup TandemKit's own `TrioIntegrationTests` use. The
app is built with `TANDEMKIT_VIRTUAL_PUMP`, so TandemKit's stand-in for CoreBluetooth reaches the pump over a local
socket instead of the radio. Pairing, TandemKit's setup and settings screens, and everything the driver exchanges with
the pump then run for real, against the emulator.

```
./trio-test-e2e --mode simulator --branch feat/tandem-closed-beta --pump faketandem                      # pre-paired
./trio-test-e2e --mode simulator --pr https://github.com/jwoglom/TandemKit/pull/609 --trio-branch feat/tandem-closed-beta \
    --pump faketandem --pump-setup walk --pump-scenario recent-doses     # the agent walks the setup; 6 h of pump history
./trio-test-ci feat/tandem-closed-beta -s jwoglom/TandemKit#609 --pump faketandem --pump-setup walk --pump-scenario recent-doses
```

| | |
|---|---|
| Build | `SWIFT_ACTIVE_COMPILATION_CONDITIONS += TANDEMKIT_VIRTUAL_PUMP` (Debug only), in its own DerivedData (`<TH_DERIVED_DATA>-virtualpump`), so switching does not rebuild the plain build's targets. Trio is built from a copy of its scheme without ThreadSanitizer, which Trio's Run action turns on: a race report can freeze the app (TandemKit `scripts/trio-test.sh` does the same) |
| faketandem | built with Go from `TH_FAKETANDEM_REPO` (jwoglom/faketandem) at `--faketandem-ref` / `TH_FAKETANDEM_REF` (main), or `TH_FAKETANDEM_DIR` / `TH_FAKETANDEM_BIN`; without Go, the `latest` release binary. One runs per checkout in the background (`runs/.tmp/faketandem.json`), on free loopback ports, and outlives `trio-test-e2e` so the agent can use it |
| Launch | every simulator launch (`th launch`, the daemon's, `db exec`'s relaunch) passes `TANDEMKIT_VIRTUAL_PUMP=<faketandem>` (`SIMCTL_CHILD_`). An app started any other way, such as from its icon after it was stopped, has no address and reports Bluetooth as unsupported |
| `--pump-setup preseed` (default) | the app starts with the pump paired. faketandem holds a random long-term key, and the app's `Documents/PumpManagerState.plist` holds a `TandemPumpManager` after a pairing with it (the key, the peripheral id from faketandem's `hello`, the 0.85 U/hr schedule). The smoke stage waits up to 2 minutes for the driver to authenticate. As in TandemKit's `TrioClosedLoopTests` |
| `--pump-setup walk` | the pump is left to be added in the app (Trio: Add pump ▸ Tandem). faketandem waits at the double-tap step (`PairStep1`). `th faketandem pairing PairStep2` makes it show its code, `123456`. The CI agent is told to walk the setup (`ci/agent-faketandem-walk.md`) |
| `--pump-scenario` | faketandem's `-scenario`: hours of pump use replayed before the app connects, giving history, IOB, a last bolus and perhaps a running temp basal, with a BasalDelivery record every 5 minutes at the rate in force. A preset (below; a dropdown in the web UI and the CI workflow) or a JSON file |
| App settings | the app's basal schedule is seeded at faketandem's 0.85 U/hr profile, so neither TandemKit's basal check nor its history reconciliation finds a difference the harness made |

The presets (`SCENARIOS` in `harness/faketandem.py`; each is a file in faketandem's `pkg/harness/scenarios`, whose
README describes it in full). All but `pump-profile-differs` run on the app's 0.85 U/hr profile. IOB is the pump's
own figure with Control-IQ off.

| Preset | What the pump did before the app connects |
|---|---|
| `recent-doses` | 6 h: boluses from the pump and from an app (the last stopped at 1.2 of 2 U), a 0% temp, a suspend and resume, a 150% temp still running; about 3.2 U IOB |
| `scheduled-basal` | 6 h of the profile's basal alone; no bolus, no IOB |
| `pump-boluses` | 6 h: four boluses from the pump's screen only, the last 15 minutes ago; about 4.9 U IOB, none from an app |
| `app-doses` | 6 h driven by another app over Bluetooth: app boluses and app temps (with their `SetTempRateResponse` records), one temp stopped early, a 50% temp still running; about 1.5 U IOB |
| `suspended-now` | 6 h: two pump boluses, then suspended from the pump's screen 45 minutes ago and still suspended; about 2.0 U IOB |
| `stopped-boluses` | 6 h: boluses stopped part-way, the last stopped before it delivered anything (`LastBolusStatus` reads 0 U); about 2.7 U IOB |
| `control-iq` | 6 h with Control-IQ on and still on: its rate moving between 0 and 1.4 U/hr, two automatic boluses and one from the pump; TandemKit's setup turns Control-IQ off, so use it with `--pump-setup walk` |
| `pump-profile-differs` | 6 h on a six-segment pump profile (0.6–1.1 U/hr) that is not the app's: TandemKit writes the app's schedule over it, and a setup history load finds basal the app did not count |
| `day-of-use` | 24 h of boluses, temps and a suspend: four times the 6 h a setup history load reads |
| `out-of-shelf-mode` | The field log's Mobi: boluses 201 days ago, a `ShelfMode` record, its clock restarted at 2008 (no record) and set on the pump to 2020, suspended for 7 h since. Setup has to move the clock 6.9 years forward; nothing from before shelf mode may reach the app. No IOB |
| `pump-reset` | 6 h: pump and app boluses, a suspend and a reset 3 h ago (clock restarted at 2008, no record), resumed, a 1.5 U pump bolus 1 h ago on that clock. Only that bolus should reach the app, at its real time. About 1.4 U IOB |
| `reboot-kept-clock` | 6 h: a 2.0 U pump bolus 45 min ago, a reboot that kept the clock (`ArmInit`, no clock change), 1.0 U 10 min ago. TandemKit takes every `ArmInit` as a reset and leaves the 2.0 U out on purpose. About 3.7 U IOB |
| `clock-drifted-ahead` | 6 h of pump boluses on a clock 7 minutes ahead with no record of it: past TandemKit's 5-minute skew threshold, so the app should show its clock alert. About 2.5 U IOB |
| `clock-nudged-back` | 6 h: the clock 3 minutes ahead, set right on the pump between two boluses a minute either side, so the later bolus is stamped first. About 2.0 U IOB |
| `clock-set-back` | 6 h: the clock set back an hour on the pump, 1.5 U on that clock, set forward again; 1.0 U after. About 2.0 U IOB |
| `clock-spring-forward`, `clock-fall-back` | 6 h: a 2.0 U pump bolus and a 150% temp running across a DST change the phone made on its own and the user then made on the pump's screen (an hour ahead / back), which leaves the pump on the phone's time; 1.0 U after. About 1.1 U IOB |
| `clock-travel-east`, `clock-travel-west` | The same across a trip three hours east (west), the phone already moved |
| `clock-travel-12h-east`, `clock-travel-12h-west` | The same across a trip of twelve hours (a `DateChange` too when the change crosses midnight) |
| `clock-set-ahead-hours` | 6 h: the clock set 6 hours ahead on the pump and left there, pump boluses either side: past the skew threshold, inside the 24-hour trust limit. About 2.1 U IOB |
| `clock-73h-ahead` | The `clock-spring-forward` doses, the clock set 73 hours ahead and left there: past the 24-hour trust limit, so setup or the app's settings have to set it. A bolus read while it is that far off is a case TandemKit still misdates (its conformance G7, G16) |
| `clock-date-set-back` | 6 h: the date set back 31 days on the pump (a `DateChange` alone), and a bolus after it stamped a month early. Past the trust limit. About 1.6 U IOB |
| `clock-jumped-back` | 6 h: the clock goes 2 days back with no record and no reboot; only a stamp running back shows it, and nothing before it can be dated. About 1.1 U IOB |
| `clock-jumped-ahead` | 6 h: the clock goes 9 years ahead with no record and no reboot, a bolus either side; the app has to set it, and a driver that carries that change back to the first bolus dates it 9 years early (TandemKit conformance L22, still open). About 1.1 U IOB |

Every preset is on faketandem's `main` (the reset and clock presets since its #60 and #61); a `--faketandem-ref` older
than a preset refuses it at start.

The reset and `clock-*` presets (`HISTORY_SCENARIOS`) test how TandemKit dates and reports the pump's history. Run
them with `--pump-setup walk`: a preseeded driver reports nothing from before it first ran and never runs setup's clock
write, so they show nothing there (`trio-test-e2e` warns). What to check is the same in each: in Trio's treatments
every pump bolus once, at the time the preset gave it, nothing from before a reset or shelf mode, nothing in the
future, and IOB near the preset's. TandemKit's conformance scenarios (G, L and M groups in its
`docs/conformance-test-plan.md`) run the same changes and pin what it should report.

### Several scenarios in one run

`--pump-scenario` takes a comma-separated list (at most 6), or `auto` (`harness/rounds.py`):

```bash
./trio-test-e2e --mode simulator --pr <TandemKit PR> --pump faketandem --pump-setup walk \
    --pump-scenario pump-reset,clock-travel-12h-east,clock-73h-ahead
./trio-test-e2e --mode simulator --pr <TandemKit PR> --pump faketandem --pump-scenario auto
```

The app is built once and each scenario is a round, tested from a new pump and a reinstalled app (an empty data
container), so nothing the driver read or Trio stored for one scenario reaches the next. `trio-test-e2e` prepares
round 1. A job (CI, the web UI) then runs one agent pass per round, each with its own `agent_minutes`, and between
two passes runs `th rounds next --run <run>`, which saves the pump's side of the finished round into
`faketandem/<n>-<scenario>/`, starts faketandem on the next scenario (the same binary), reinstalls and seeds the app
and gets it to its home screen with the simulated CGM. A job's agent cannot run `rounds next` (it replaces what the
job set up); a terminal session handed the run by `trio-test-e2e` is told to run it itself.

`auto` asks a small model (`harness/scenarioscope.py`, `TH_SCOPE_MODEL`, default `claude-haiku-5-5`) to pick 1 to 4 presets from
the run's PRs, most telling first; without Claude, history or pump clock code in the changed files picks a reset, a
12-hour trip, the clock 73 hours ahead and `out-of-shelf-mode`, and anything else `recent-doses` and `app-doses`.
Under `auto`, the reset and `clock-*` presets are set up in the app (walk) whatever `--pump-setup` says.

One run holds every round: a `round` step opens each in the report, and each pass records its own scenario's verdict
with `run finish`, kept per round (`th rounds status`). The run's status is the worst of them, partial at best when a
round has no verdict or never ran, and its summary (the PR comment's) lists each scenario's verdict on a line of its
own. `agent-summary.md` has a section per scenario.
In CI (the TandemKit workflows): `pump_scenario` `auto`, or `pump_scenarios` for a list (the job's time limit rises to 6 hours for either). In
the web UI: "Pump history" `auto`, or "Several, one after another". `trio-test-ci --pump-scenario a,b,c` sends a list
as `pump_scenarios`.

`th faketandem start|stop|status|seed|pairing|history|scenario|api` controls the emulator and reads what the pump
holds (`th faketandem --help`). The CI agent reaches it through the sim daemon, because the agent's sandbox has no
network. `stop --save` writes the pump's state, history log, request log and log into the run's `faketandem/`, and CI
and the web UI do that at the end of a job. In CI: the "Trio e2e (TandemKit)" and "Loop e2e (TandemKit)" workflows,
with `pump_setup`, `pump_scenario` and `faketandem_ref`, and Go set up by `actions/setup-go`. In the web UI: "Pump (simulator)". Only emulated values are used. faketandem's
serial number, key and history are made up.

## Omnipod on the pod emulator (`--pump pod-dash`, `--pump pod-o5`)

To test OmnipodKit without a pod, the app's pump can be an Omnipod DASH or an Omnipod 5 emulated by
[pod](https://github.com/LoopKit/pod). The app is an ordinary simulator build, launched with
[ImpossiBLE](https://github.com/mickeyl/ImpossiBLE) injected: CoreBluetooth shims that speak to the pod over a Unix
socket instead of the radio. OmnipodKit mocks pod commands in the Simulator unless it finds ImpossiBLE, and then
pairs, primes and runs the simulated pod as it would a real one. Pairing, the pod's setup and settings screens, and
every command the driver sends then run for real, against the emulator.

```
./trio-test-e2e --mode simulator --branch dev --pump pod-dash                 # Trio dev; the smoke stage pairs the pod
./trio-test-e2e --mode simulator --pr <OmnipodKit PR> --pump pod-o5 --pump-setup walk   # an Omnipod 5, left for the agent to pair
./trio-test-e2e --app loop --mode simulator --branch next-dev --pump pod-dash           # Loop
./trio-test-ci dev --pump pod-dash
```

| | |
|---|---|
| The app | needs an OmnipodKit that looks for ImpossiBLE (`OmniPumpManager.mocksPod` checks for its `CBSPeripheral` class). Trio `dev` and LoopWorkspace `next-dev` pin one (loopandlearn/OmnipodKit `next-dev`); LoopWorkspace `feat/tandem-closed-beta`, the harness's default for Loop, does not yet: use `--branch next-dev` or `--submodule OmnipodKit@next-dev`. A run checks the checkout before it builds and refuses one whose app could only mock the pod (`TH_POD_ASSUME_SUPPORTED=1` skips the check). Any configuration, and for a DASH any build: `--skip-build` works |
| pod | built with Go from `TH_POD_REPO` (LoopKit/pod) at `--pod-ref` / `TH_POD_REF` (main), or `TH_POD_DIR` / `TH_POD_BIN`. One runs per checkout in the background (`runs/.tmp/pod.json`), with `-transport impossible`, its control panel API on a free loopback port and its own state in `runs/.tmp/pod-state.toml`, and outlives `trio-test-e2e` so the agent can use it. It serves `/tmp/impossible.sock` (`TH_POD_SOCKET`), the one socket ImpossiBLE's library connects to, so ImpossiBLE's menu bar app, g7sim or another checkout's pod must not be serving it |
| ImpossiBLE | `build/impossible/libImpossiBLE-<hash>.dylib`, built with Xcode's clang for both simulator architectures: the commit LoopKit/g7sim's `simulator/build-impossible.sh` pins, with g7sim's patches (`TH_G7SIM_REPO`, `TH_G7SIM_REF`), which fix where ImpossiBLE behaves unlike CoreBluetooth in ways the device drivers trip on. `TH_IMPOSSIBLE_DYLIB` names one built elsewhere; `th pod library` builds it and prints its path |
| Launch | while the pod's record stands, every simulator launch (`th launch`, the daemon's, `db exec`'s relaunch) injects the library (`SIMCTL_CHILD_DYLD_INSERT_LIBRARIES`, joined with `th versionmock`'s shim when both are set). `th pod stop` ends that, and a later run with another pump stops a pod an earlier run left. An app started any other way, such as from its icon, has no ImpossiBLE and **mocks the pod**: its screens work and the pod hears nothing |
| `--pump pod-o5` | OmnipodKit will not begin an Omnipod 5 pairing without a controller signing key and certificate chain, which a phone downloads through App Attest and the Simulator cannot. pod's `cmd/o5keypair` makes a self-signed set (`build/pod-o5/O5Data.swift`, or `TH_POD_O5DATA`), and the build has it in the checkout's `OmnipodKit/OmnipodKit/` (a synchronized folder, so no project change) only while xcodebuild runs. It pairs with the emulator and nothing else. Every build first removes one an interrupted build left behind, so it cannot reach a phone build; a checkout's own `O5Data.swift` is used as it is and never removed. `th build --o5-data` is the same build by hand |
| `--pump-setup preseed` (default) | the agent starts with the pod paired and running. Nothing can be seeded for a pod (pairing is a key exchange with it), so after the fake CGM the smoke stage drives the app's own setup: Add pump ▸ Omnipod, the pod type, Pair Pod, priming (about a minute), Attach Pod, the Insert Cannula slide button, Setup Complete (`th flow add-pod`, `harness/flows/omnipod.py`). The pod itself is the judge: the stage passes when the pod reports it is paired and delivering. A setup that fails is recorded like any other setup problem and left on the screen it stopped at for the agent |
| `--pump-setup walk` | the pod is left unpaired, and the CI agent is told to pair it (`ci/agent-pod.md`, "Pairing a pod") |
| Pod changes | a small supervisor keeps one pod running, as pod's `run.sh` does on a Raspberry Pi: a pod that crashes (`th pod crash before|after` makes it, to test unacknowledged commands) comes back with its state, and a pod deactivated in the app, which exits, is replaced by a new, unpaired pod of the same type, so the app finds one to pair. `th pod new` replaces the pod without the app being told |

`th pod` controls the emulator and reads what the pod holds (`th pod --help`): `start [--mode dash|o5] [--keep]`,
`stop [--save]`, `new`, `status [--json|--field paired]`, `log [--last N --grep RE --supervisor]`, and the pod's
control panel actions: `reservoir U`, `age 71h30m`, `alerts low-reservoir ...|clear`, `fault occlusion|0x14|clear`,
`crash before|after`, `ignore N`, `hangup N [--after-answering]`, `fail-connects N` (`ci/agent-pod.md` has the
recipes), with `api` and `command` for anything else. The CI agent reaches it through the sim daemon, because the
agent's sandbox has no network; there `pod new` works and `pod start|stop` are refused. `stop --save` writes the pod's
status and log into the run's `pod/`, and CI and the web UI do that at the end of a job. By hand:

```
th --target sim build --branch dev            # add --o5-data for an Omnipod 5
th --target sim install --reinstall
th pod start                                  # --mode o5 for an Omnipod 5
th --target sim launch --preseed-onboarding   # always th launch: it injects ImpossiBLE
th flow add-cgm-sim ; th flow add-pod
th pod status ; th pod reservoir 8 ; th pod fault occlusion
th pod stop
```

In CI: the "Trio e2e (DASH)", "Trio e2e (O5)", "Loop e2e (DASH)" and "Loop e2e (O5)" workflows, with `pump_setup`
and `pod_ref` (`trio-test-ci --pump pod-dash|pod-o5 [--pod-ref REF]`); Loop's default to `next-dev`. In the web UI:
"Pump (simulator)".
Only emulated values are used: the pod's id, lot number and keys are the emulator's. Not covered: a pod on the phone
(over real Bluetooth pod needs a Linux radio, such as a Raspberry Pi), an Omnipod Classic (nothing simulates a
RileyLink), and a sensor beside the pod (one provider per socket; g7sim's `impossible-mux` joins several, by hand with
`TH_POD_SOCKET`). The pod emulates a pod's protocol, not its pump: nothing here says how a real pod delivers insulin.

## FreeStyle Libre 3 on libre3sim (`--cgm libre3`)

To test LibreLoop, or what Trio does with a sensor that reports every minute, Trio's CGM can be a FreeStyle Libre 3
emulated by [libre3sim](https://github.com/LoopKit/libre3sim) instead of the Glucose Simulator. As with a pod, the app is
an ordinary simulator build launched with ImpossiBLE injected; LibreLoop then pairs the sensor, reads it, reconnects to it
and backfills from it as it would a real one.

```
./trio-test-e2e --mode simulator --branch dev --cgm libre3        # the smoke stage pairs the sensor through the app's screens
./trio-test-ci 1925 --cgm libre3                                  # Trio e2e (simulator), with its cgm input
```

| | |
|---|---|
| Where | Trio on the simulator, with the Pump Simulator or `--pump faketandem`. Refused with a pod (an app reaches one ImpossiBLE provider), on a phone, and for Loop (the harness does not drive LibreLoop's setup there) |
| The app | needs a LibreLoop with libre3sim support (`LibreLoopSimulator.swift`). Trio `dev` pins one. A run checks the checkout before it builds (`TH_LIBRE3_ASSUME_SUPPORTED=1` skips the check) |
| libre3sim | built with Go from `TH_LIBRE3SIM_REPO` at `TH_LIBRE3SIM_REF`, a pinned commit, or `TH_LIBRE3SIM_DIR` / `TH_LIBRE3SIM_BIN`. One runs per checkout in the background (`runs/.tmp/libre3.json`), on a socket of the checkout's own (`TH_LIBRE3SIM_SOCKET`) and a free loopback port |
| ImpossiBLE | `build/impossible-libre3sim/`, built as a pod's is, but with the commit and patches libre3sim pins, one of which lets the launch name the socket. `TH_IMPOSSIBLE_DYLIB` names one built elsewhere |
| The sensor | starts worn for 3 hours, so it has readings at once. It sends one a minute, and LibreLoop passes on one per 270 s, about every fifth; its log calls the others "throttled" |

`th libre3` controls it: `start [--age 3h --days 14 --warmup 60m --keep]`, `stop [--save]`, `new` (a new, unpaired sensor;
`--age 0` for one still in its applicator), `status [--json|--field glucose]`, `glucose 180 [--mode fixed|sine|walk]`,
`disconnect`, `out-of-range MINUTES`, `terminate [--reason terminated|replace|insertion-failure]`, `log [--last N --grep
RE --count]`. The CI agent reaches it through the sim daemon (`ci/agent-libre3.md`); `start` and `stop` are refused there.
`stop --save` writes the sensor's status and log into the run's `libre3/`. By hand: `th libre3 start`, `th --target sim
launch --preseed-onboarding` (always `th launch`: from its icon the app cannot reach the sensor), `th flow add-libre3`.
In the web UI: "CGM (simulator)". The sensor, its keys and its glucose are made up. libre3sim answers for the sensor's NFC
tag, so nothing here tests NFC, real Bluetooth, or a real sensor's accuracy.

## Dexcom G7 on g7sim (`--cgm g7`)

To test G7SensorKit's own pairing (without the Dexcom app), or what Trio does with a sensor that reports every 5 minutes,
Trio's CGM can be a Dexcom G7 emulated by [g7sim](https://github.com/LoopKit/g7sim). It works as the Libre 3 does
(`harness/cgmsim.py` has what they share), and one of the two runs at a time.

```
./trio-test-e2e --mode simulator --branch dev --cgm g7            # the smoke stage pairs the sensor through the app's screens
./trio-test-ci 1925 --cgm g7                                      # Trio e2e (simulator), with its cgm input
```

| | |
|---|---|
| Where | as the Libre 3: Trio on the simulator, with the Pump Simulator or `--pump faketandem`, not with a pod |
| The app | needs a G7SensorKit that pairs over ImpossiBLE in the Simulator (`G7PairingService.swift`); nightscout/Trio's `dev` and `feat/tandem` pin one (jwoglom/Trio's `feat/tandem` an older one, without). Others only act out the pairing. A run checks the checkout before it builds (`TH_G7_ASSUME_SUPPORTED=1` skips the check) |
| g7sim | built with Go from `TH_G7CGM_REPO` at `TH_G7CGM_REF`, a pinned commit, or `TH_G7CGM_DIR` / `TH_G7CGM_BIN`. One runs per checkout in the background (`runs/.tmp/g7.json`), on a socket of the checkout's own (`TH_G7CGM_SOCKET`) and a free loopback port. `TH_G7SIM_REPO` / `TH_G7SIM_REF` are a pod's: where its ImpossiBLE comes from |
| ImpossiBLE | `build/impossible-g7sim/`, built as a pod's is, plus `harness/patches/impossible-socket.patch` (libre3sim's), which lets the launch name the socket |
| The sensor | starts inserted 3 hours ago, so it has readings at once. Every 5 minutes it makes one and advertises, and the app connects for some seconds, collects it and is disconnected: "disconnected" between readings is normal. It keeps 24 hours of readings, from which the app backfills |
| Its code | the Simulator has no camera, so "Scan Applicator" always answers with one code and serial number, which the first sensor has. Once the app has paired it, `new` gives a sensor with others, and its code is typed ("Enter Code by Hand") |

The smoke stage counts the sensor as paired when g7sim says that the app has authenticated and collected a reading.
`th g7` controls it. As for the Libre 3: `start [--age 3h --days 10|15 --warmup 27m --model g7|oneplus|stelo --keep]`,
`stop [--save]`, `new` (the same options), `status`, `glucose 180 [--mode fixed|sine|walk]`, `out-of-range MINUTES` (0:
back now), `terminate [--reason failed|expired|ended]`, `log`. Its own: `readings [--last N]` (each reading's time and
value, and whether the app got it live, by backfill or not at all), `state NAME` (what the next readings report instead of
a glucose: `warmup`, `noise`, `issue`, `session-expired`, ...; `ok` goes back), `forget` (the sensor drops the app's key and
bond) and `bond` (either side loses its half, or how the phone answers a pairing request). The CI agent has them in
`ci/agent-g7.md`. `stop --save` writes status, log and readings into the run's `g7/`. By hand: `th g7 start`, `th --target
sim launch --preseed-onboarding`, `th flow add-g7`. The sensor, its keys and its glucose are made up; nothing here tests
real Bluetooth, the applicator's scan, or the Dexcom app beside Trio.

## Nightscout beside the simulator (`--nightscout`)

To test what Trio uploads, a run can have a real [Nightscout](https://github.com/nightscout/cgm-remote-monitor) of its
own, empty at the start, with Trio connected to it and uploading. Off unless asked for; Trio on the simulator only (a
phone and Loop are refused).

```
./trio-test-e2e --mode simulator --branch dev --nightscout         # with any --pump
./trio-test-ci dev --nightscout
```

| | |
|---|---|
| Nightscout | release `15.0.9` (`TH_NIGHTSCOUT_VERSION` for another), cloned at a pinned commit and built once with `npm ci` (about a minute; needs Node.js 20 or newer). `TH_NIGHTSCOUT_DIR` runs a built checkout instead. Alarms are off, reading needs no login, and it is given no key of any outside service |
| MongoDB | the official `mongod` 7.0.28 for macOS (arm64 or x86_64), downloaded once and checked against a pinned SHA-256; `TH_NIGHTSCOUT_MONGOD` names another. Nothing is installed. (Nightscout's compose file has 5.0, which has no macOS build; 7.0 is the newest its driver supports) |
| Cache | both stay in `build/nightscout`, or `TH_NIGHTSCOUT_CACHE`: `/Volumes/work/cache/nightscout` in CI, which outlives a job |
| Address | `https://localhost:<port>`: Trio takes only `https://`, so a small proxy in the harness (`harness/nsproxy.py`) ends TLS and passes everything on, WebSockets included. All of it listens on 127.0.0.1, on free ports |
| Certificate | signed by a CA made for this checkout, whose key is deleted once it has signed that one certificate. The CA is trusted in the harness's simulator (`simctl keychain <udid> add-root-cert`), never in the Mac's keychain |
| Secrets | the API secret is new at each start. It and the certificate's key stay in `runs/.tmp/nightscout` (0700), and are in no log, run or artifact; push tokens and the team ID in what Trio uploads are hidden |
| Set-up | the smoke stage goes through Settings ▸ Services ▸ Nightscout: Connect (URL, API secret), then Upload ▸ Allow Uploading to Nightscout and Upload Glucose (`th nightscout connect`, `harness/flows/nightscout.py`). With onboarding pre-seeded the app also gets Trio's default therapy settings as saved ones, since it uploads no profile without them. A set-up that fails is left to the agent, like any other |

`th nightscout` reads and steers it (`th nightscout --help`):
- `status`, `entries`, `treatments`, `devicestatus`, `profile`: what Nightscout holds.
- `requests [--path entries --status failed --since 300 --bodies --count]`: every request its API got. Nightscout stores
  a reading under its time and type, so one uploaded twice is one entry there and two requests here.
- `fail --status 503 | --refuse | --delay 70`, `[--for SECONDS] [--count N] [--path entries] [--method POST]`, and `fail
  --clear`: requests fail until cleared, for a time or for a number of them. `--refuse` closes the port, as a server that
  is down does; with `--count` each connection is accepted and reset instead, since a closed port counts nothing.
- `open [--stay]`: a screenshot of Nightscout's page in the simulator's Safari, then back to Trio.
- `connect`, `log`, and `start` / `stop [--save]` by hand.

`stop --save` writes what it holds, `requests.jsonl` and its log into the run's `nightscout/`; CI and the web UI do that
at the end of a job. The CI agent reaches all of it through the sim daemon, except `start` and `stop`, which are refused
there (`ci/agent-nightscout.md` is what it is told). In CI: the `nightscout` input of Trio's workflows and of Combined
e2e, with Node.js set up by `actions/setup-node`. In the web UI: "Upload to a Nightscout beside the simulator".

## Version check and blacklist (`th versionmock`)

Trio's version checker (`Trio/Sources/Services/AppVersionChecker/AppVersionChecker.swift`) fetches
`blacklisted-versions.json` and `Config.xcconfig` from raw.githubusercontent.com at every activation and compares them
with the build's version and, since nightscout/Trio#1798, the branch and commit in `BuildDetails.plist`; a blacklisted
build gets an "Update Required" alert (at most once a day) and Settings shows "Warning: Known issues. Update now.".
`th versionmock` tests that against any build and any blacklist without changing the app: a shim
(`harness/shims/THVersionMock.m`, compiled on first use with `xcrun clang`) is loaded into the app at launch, answers
those requests from fixtures and overrides what the app reads as its version, branch and SHA.

```bash
th versionmock set --version 0.6.0.12 --branch dev --sha a1b2c3d \
    --blacklist-entry '{"version": "", "sha": "a1b2c3d", "message": "Fixes a bolus issue."}' --relaunch
th versionmock check --expect update-required --message "Fixes a bolus issue." --dismiss   # exit 1 on a mismatch
th versionmock log            # what the shim overrode, and every request it answered
th versionmock clear          # stop (the running app keeps it until relaunched)

th test version-check --scenarios harness/scenarios/versionmock-branch-sha.json [--settings] [--only NAME]
th test version-check --scenarios ... --legacy   # on a build from before #1798: each scenario's expect_legacy
```

- `set`: `--version`/`--build-number` (Info.plist; `--dev-version` = `AppDevVersion`, what Settings shows,
  default `--version`: a dev build is `--version 1.0.2 --dev-version 1.0.2.83`), `--branch`/`--sha` (`""` = none recorded), `--build-detail K=V`,
  `--info K=V` (`K=` removes a key); `--blacklist FILE` or `--blacklist-entry JSON` (repeatable), `--blacklist-status N`;
  `--latest`/`--latest-dev` (APP_VERSION in main's / dev's Config.xcconfig; `--latest` defaults to `--version`, so no
  "Update Available" unless asked for); `--fail blacklist|config|dev-config` (a network error); `--route URL
  FILE|status:N|offline|timeout` for any other URL. What is not given is not touched: without `--blacklist*` the real
  file is fetched.
- Each `set` (and `reset`) has the shim remove the checker's cached answer and its "last shown" stamps once, at the next
  launch (`--reset-every-launch`: at every launch); without that a cached answer up to 24 hours old and the once-a-day
  limit would hide the result.
- Simulator: every `simctl launch` of the app the mock was set for (`th launch`, the daemon's, the pipeline's) gets
  `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES`, and the config goes into the app's data container (`Library/th-versionmock/`),
  so it survives a reinstall. Phone (rooted-vnc): the shim is installed as a MobileSubstrate/ElleKit library filtered to
  the app's bundle id (`/var/jb/Library/MobileSubstrate/DynamicLibraries/THVersionMock.*`, inert without a config;
  `clear --remove-shim` deletes it) and the config is copied into the container over SSH. iphone-usb cannot load it.
- A scenario file (`harness/scenarios/versionmock-branch-sha.json`, covering every entry shape #1798 supports, malformed
  entries, offline/404, and the cache being keyed on the SHA) lists builds and what each should show. `test
  version-check` sets, relaunches, waits for the alert (or for the blacklist to be served and none to follow), checks the
  alert's kind and appended message, and with `--settings` the Settings warning; one screenshot step per scenario.
  `expect.fetch` says whether the app must fetch the blacklist on that launch, and `"reset": false` keeps the previous
  scenario's cache. It records into the current run (a job's, or `--run`; `--new-run` for one of its own), and `--part I/N`
  runs one of N slices, for a job's agent, which has 5 minutes per command. `tests/test_versionmock.py` checks the file's expectations against #1798's matching rules.
- The alert does not show when something else is presented at activation (`showAlert` gives up); the harness builds
  with `DEV_BRANCH_WARNING_DISABLED`, so a mocked branch does not raise the development-branch warning.

## How it works

Three connection modes (`--mode` / `--target`):

| Piece | `simulator` | `rooted-vnc` (jailbroken iPhone) | `iphone-usb` (any iPhone, no root) |
|---|---|---|---|
| Build | `xcodebuild`, ad-hoc signing, same flags as Trio CI | unsigned build fake-signed with `codesign -s -` → `Trio.ipa` | automatic signing (`TH_DEVELOPER_TEAM`, Apple ID in Xcode) = `th build --xcode` |
| Install / launch | `simctl install/launch` | `pymobiledevice3 apps install` via **AppSync Unified**; `uiopen` over SSH | `xcrun devicectl` install (`th install --xcode`); launch via Spotlight (⌘3) in the mirror |
| Screenshots | `simctl io screenshot` | **TrollVNC** framebuffer (native px) over Wi-Fi or USB (`iproxy`) | **iPhone Mirroring** window capture (phone-harness, MIT) |
| Taps / typing | **WebDriverAgent** | VNC pointer/keyboard (right-click Home, middle Power) | HID-level CGEvents into the mirror window |
| Find elements | accessibility tree (`th tree`, `th tap-text`) | tesseract OCR | Apple Vision OCR (phone-harness) |
| Skip onboarding | write `Documents/onboardingCompleted.plist` | same, over SSH (+ Crashlytics off) | not possible → `th flow onboarding-walk` |
| Diagnostics | `th sim …`, `th wda …` | `th device ssh/diag/vnc-restart/unlock` | `th device mirror-status`; iPhone Mirroring must be paired and the phone locked |

All coordinates the CLI accepts are **screenshot pixels**, so an agent can look at a PNG and tap what it sees on both targets.

Python package `harness/` (CLIs `trio-test-e2e`, `bin/th`), Claude skills in `.claude/skills/` (symlinked into `~/.claude/skills` by `install.sh`):

- `trio-test-e2e` — runs `trio-test-e2e`, then the PR-specific testing + report + comment prompt
- `trio-test` — the chained workflow, stage by stage, pointing at the per-stage skills
- per stage: `trio-sim-setup`, `trio-phone-setup`, `trio-checkout`, `trio-build`, `trio-install`, `trio-launch`,
  `trio-fake-devices`, `trio-pr-plan`, `trio-ui-drive`, `trio-report`

Signing settings never touch the checkout: they are passed with `xcodebuild -xcconfig build/override-<target>.xcconfig`; a
user-written `ConfigOverride.xcconfig` in the checkout is read for its `DEVELOPER_TEAM` and otherwise left alone.

Source selection: `TRIO_REPO` is the checkout the harness uses (this machine: `~/repos/Trio`; default elsewhere:
`<harness>/Trio`, cloned on demand with `TH_TRIO_REFERENCE` as a git reference). A PR on a submodule repo is detected
through `.gitmodules` of the candidate Trio branches (`--trio-branch`, `TH_TRIO_BASE_BRANCH`, dev, feat/tandem, main).
`--cherry-pick SPEC` (repeatable; "Add cherry-pick" under the Trio field in the web UI, `cherry_pick` in CI) applies
commits onto whatever Trio was checked out, in order, locally. A SPEC is a Trio PR (its own commits as GitHub lists them,
merges skipped; this works for merged PRs too), a commit sha, a range `A..B`, or a branch (its commits on neither the
checkout nor `TH_TRIO_BASE_BRANCH`). For example, `--branch upstream:feat/tandem-closed-beta --cherry-pick
nightscout/Trio#1580` tests a dev PR on the branch that has TandemKit. `--submodule-cherry-pick SPEC` does the same for a
submodule, after the overrides: a submodule PR (link or `owner/repo#N`), `NAME@sha`, `NAME@A..B`, or `NAME@branch` (its
commits on neither the submodule's checkout nor its repo's default branch). NAME is the submodule, or `owner/repo` to
fetch from that repo. Commits already in the history are dropped. A conflict stops the checkout with the commit and files
named, and puts the repo back where it was. The first cherry-picked PR gets the PR comment when the run has no PR of its
own, and its description goes into `pr.md`.

Build caching: one persistent DerivedData (`TH_DERIVED_DATA`, ~11 GB here) holds the resolved SwiftPM packages, the
module cache and every target's incremental state. What used to defeat it is git: every file git writes gets the current
time as its mtime, and each checkout rewrites files that end up byte-identical (a submodule reset before an override, a
cherry-pick re-applied onto its base), which Xcode and the Swift driver read as changes; the dependency cascade then
recompiled the whole Trio module (about 700 files, 7-8 min on this Mac) even for an unchanged PR. After every checkout the
harness therefore stamps each clean tracked file, in the checkout and all submodules, with an mtime derived from its git
blob hash (`stabilize_mtimes` in `harness/build.py`): identical content always carries the identical timestamp, so only
real changes reach the compiler, and a changed file (a different blob) still gets a different mtime. Files with
uncommitted changes keep their real mtime. `TH_STABLE_MTIMES=0` turns it off; `--clean` still wipes DerivedData.

## Setup

```
./install.sh            # brew deps (libusbmuxd, tesseract, idb-companion), .venv, harness.env, skill symlinks
./bootstrap-xcode.sh    # if Xcode is missing (see below)
./trio-test-harness doctor
```

`harness.env` (gitignored) holds machine-specific settings — Apple team id, VNC password, simulator model. See `harness.env.example`.

Git transport: every GitHub URL (Trio, forks, submodules, and any private repo) is rewritten to one protocol,
`TH_GIT_PROTOCOL=ssh` (default; needs your key in ssh-agent) or `https` (authenticates through the `gh` login). Override per
command with `th --git-protocol https …` or `trio-test-e2e --git-protocol https …`; `th doctor` reports whether it works.

### Simulator input backend
`th wda build` compiles appium's WebDriverAgent (cloned into `vendor/`) for the simulator; `th wda start` keeps it running
(`xcodebuild test-without-building`) on port 8100. The simulator driver uses it for taps, typing and the accessibility tree
and falls back to idb when `idb_companion` is installed (Homebrew cannot build idb on this Intel/macOS 15 Mac).

### Xcode
Trio dev needs **Xcode 26.2 or newer** (iOS 26 SDK APIs). On macOS 26 install the current Xcode from the App Store or
`xcodes install --latest`, then `th sim install-runtime`. `bootstrap-xcode.sh` automates the xip/xcodes install, license,
first-launch components and runtime download (it was written for a macOS 15 Intel Mac, where 26.3 was the ceiling).
The harness never needs `xcode-select`; it sets `DEVELOPER_DIR` per command (`TH_XCODE_APP` or newest `/Applications/Xcode*.app`).

See `docs/HANDOFF.md` for the current state and `docs/phone-setup.md` for the iPhone.

### Phone prerequisites
`rooted-vnc`:
- Jailbroken iPhone with **TrollVNC** enabled (Settings ▸ TrollVNC), port 5901. Put `TH_VNC_HOST`, `TH_VNC_PASSWORD`, `TH_DEVICE_PASSCODE` in `.env`.
- `th device vnc-check` grabs a frame; `th device list` shows the USB/usbmuxd view.
- Installing builds: **AppSync Unified** on the phone + `th --target rooted-vnc install --appsync` (pymobiledevice3 over USB);
  or TrollStore (iOS ≤ 17 only) via `--trollstore`.
- Details: `docs/phone-setup.md`.

Any iPhone, no jailbreak (**Xcode install**): `th build --xcode` signs with your team (the checkout's `ConfigOverride.xcconfig`,
else `TH_DEVELOPER_TEAM`; Apple ID in Xcode), then `th install --xcode [--device <udid|name>]` installs it with
`xcrun devicectl`, as Xcode's Run does. Default device: `TH_XCODE_DEVICE`, else the only paired iPhone on USB. Needs Developer
Mode, and the phone unlocked while installing. Install only — driving the phone needs `rooted-vnc` or `iphone-usb`.

`iphone-usb` (macOS iPhone Mirroring, built on [phone-harness](https://github.com/ShawnPana/phone-harness), vendored under `vendor/`):
- Mac and iPhone on the **same Apple ID**, Bluetooth + Wi-Fi on, iPhone Mirroring paired once (open the app, confirm on the phone), phone **locked** while mirroring.
- Terminal granted Accessibility + Screen Recording. `th device mirror-status` shows the window; `th --target iphone-usb shot` captures it.
- Installing needs a properly signed build (`TH_DEVELOPER_TEAM`) and Developer Mode on the phone; onboarding is walked (no root to pre-seed).

## Notification and alarm permission (`th permissions`)

A simulator cannot be told to grant an app notification or AlarmKit permission (`xcrun simctl privacy` covers
neither), and a pre-seeded Trio onboarding skips the step that asks for them, so a run used to have no notification
banners, nothing on the lock screen and no iOS 26 alarm (Trio's critical alerts then fall back to in-app audio).
`th permissions grant` relaunches the app with a shim (`harness/shims/THPermissions.swift`, compiled on first use with
`xcrun swiftc` for this Mac's simulator architecture) that asks iOS for both once the app is active, the way onboarding
would, and taps "Allow" on the prompts. The grant is real and stays until the app is uninstalled.

```bash
th permissions grant                       # alert, sound, badge + AlarmKit (via Settings if no prompt); exit 1 unless all granted
th permissions grant --notifications alert,sound,badge,criticalAlert --no-alarmkit
th permissions status [--json]             # what iOS answered: notifications, each setting, alarmkit
```

- `trio-test-e2e --permissions auto|grant|skip`: `auto` (the default) does this at the launch stage on the simulator
  whenever onboarding is pre-seeded and the app does not ask after that (Trio; Loop asks for its own after a pre-seeded
  onboarding, which `stage_home` answers). The run records the answer as a `permissions` step and in its meta.
- The shim goes into that one launch only (`SIMCTL_CHILD_DYLD_INSERT_LIBRARIES`, joined with `th versionmock`'s and
  ImpossiBLE's), is inert without its config in the app's data container (`Library/th-permissions/`), and writes
  `status.json` there. It does not ask AlarmKit for an app without `NSAlarmKitUsageDescription`.
- AlarmKit on the iOS 27 simulator: iOS answers the request with "denied" and never shows its prompt (a real phone
  shows it). Switching the permission on in the Settings app works, so when AlarmKit comes back denied the harness opens
  Settings > Apps > the app, turns its alarm switch on, closes Settings and launches the app with the shim once more to
  read the new answer (`status` then says `alarmkit authorized (switched on in Settings)`). `--no-settings` skips this.
  The step records a `permissions-settings` screenshot; when it finds no row or switch, the log lists what Settings showed.
- Simulator only: on a phone, allow the prompts by hand (or walk onboarding).

## CLI overview (`./trio-test-harness --help`; `th` = short alias in `bin/`)
`doctor` · `build` · `install` · `launch` · `sim {list,runtimes,install-runtime,boot,shutdown,erase,container,defaults,openurl}` ·
`device {list,vnc-check,serve-ipa,wake,ssh,diag,vnc-restart,kill,apps}` · `faketandem {start,stop,seed,status,pairing,history,scenario,api,fault,clock,set,suspend,resume,alert,alarm,malfunction,reminder,cgmalert,cartridge,bolus,tempbasal,log,transport}` · `pod {start,stop,new,status,log,api,command,reservoir,age,alerts,fault,crash,ignore,hangup,fail-connects,library,o5data}` · `libre3 {start,stop,new,status,glucose,disconnect,out-of-range,terminate,log}` · `g7 {start,stop,new,status,readings,glucose,out-of-range,state,terminate,forget,bond,log}` · `nightscout {start,stop,status,entries,treatments,devicestatus,profile,requests,fail,connect,open,log}` · `faceid {enroll,match,nomatch}` · `job run` · `daemon {start,stop,status,restart}` · `wda {build,start,stop,status}` · `watch {pair,status,agent}` · `shot` · `tap` · `swipe` · `drag` · `scroll` · `type` · `key [--count N]` · `home` · `crown` · `tap-text` · `find` ·
`tree` · `wait-text` · `ocr` · `logs [trio|tandem|watch|all] [--count]` · `db {stores,tables,schema,query,exec}` · `oslog` · `crashes` · `files {ls,cat}` · `perf` · `run {new,current,use,note,finish,list,steps}` · `report {html,pr,markdown}` ·
`flow {onboarding-walk,add-cgm-sim,add-pump-sim,add-pod,add-libre3,add-g7,back-home,dismiss,at-home,tandem-feature-flags,tandem-feature-flag}` · `test {smoke,version-check}` ·
`versionmock {set,check,log,show,reset,clear,build}` · `permissions {grant,status,clear,build}`

`--target`, `--app` and `--git-protocol` work before or after the subcommand (`th faketandem status --target sim`).
`th wait N` waits; `th wait --until "logs trio --since 2m" --matches REGEX [--timeout N] [--every S]` re-runs a harness
subcommand in-process (no shell) until a line of its output matches, prints that line, and exits 1 at the timeout; both
stay under the 280 s cap a job's agent has per call. The CI agent cannot pipe, so the commands filter themselves:
`faketandem status --field basal.temp_active` (also `faketandem api GET PATH --field a.b.0.c`), `faketandem history
--type BasalDelivery --last 3 [--since 10m|SEQ] [--json|--count]`, `logs ... --count`, `key backspace --count 12`.
The typed pump wrappers over faketandem's HTTP API (`ci/agent-faketandem.md` has the recipes):
`faketandem fault add KIND [--message M --delay-ms N --every --error-code N --index N]|clear|list`, `clock
[--offset-seconds|--advance-seconds/--advance-ticks|--set ISO|--zone TZ|--shift-pump-time|--pump-local-time|--real]`,
`set KEY=VALUE...` (values are JSON, nested too: `refusals='{"temp_rate_while_running":false}'`), `suspend [--reason occlusion|alarm] [--keep-temp]`, `resume`,
`alert|alarm|malfunction [--fault-id N]|reminder|cgmalert raise|clear NAME_OR_BIT [--message M]`, `cartridge ready|insert --units N`, `bolus start|stall|resume|abort|complete`,
`tempbasal start|stop`, `log [--last N --message RE --count]`, `transport [--mtu N]`. `faketandem api` also turns
`fill_tubing` into `filltubing`, matches `/api/settings/<Message>` names case-insensitively, and appends faketandem's
valid modes, routes and fault kinds to its bare errors. `th pod` is the same for the Omnipod emulator
(`pod status --field paired`; "Omnipod on the pod emulator" lists its wrappers).

## Tests
`python -m unittest discover -s tests` (Python 3.10+, `requests` installed; no Mac, simulator or pump needed). They run the
CLI against a stub HTTP faketandem and stub drivers (`tests/support.py`): the `wait --until` loop, field extraction,
history filters, path normalisation, the wrappers' requests, and `--target` in both positions. `tests/test_pod.py` does
the same for the pod emulator: `th pod` against a stub pod, the supervisor around a stand-in pod binary, the Omnipod 5
registration data's stay in the checkout, and the pairing flow over a scripted screen. `tests/test_libre3.py` and
`tests/test_g7.py` are the same for the Libre 3 and Dexcom G7 emulators.
`tests/test_nightscout.py` runs
the real supervisor, TLS proxy and certificate around stand-in `node` and `mongod` programs (it needs `openssl`).

`tap X Y --count 3` sends a triple tap as one gesture (WebDriverAgent's W3C actions on the simulator, one RFB burst over
TrollVNC); `th flow tandem-feature-flag controlIQSupport` uses it to reveal TandemKit's hidden feature flag list and turn one on.

Runs live in `runs/<timestamp>-<name>/` (`screenshots/`, `steps.jsonl`, `run.json`, `report.html`).

`th docs search "<words>" | toc | page <path or URL>[#section]` reads https://triodocs.org (Trio's MkDocs documentation) as
text: search runs over the site's own search index (every section's title and text) and prints links and snippets, `toc`
lists all pages as a tree (from the sitemap), `page` prints a page's article (headings, lists, tables, admonitions,
links) or one section. Pages are cached for a day in `runs/.tmp/triodocs/`. The web UI/CI agent's sandbox allows
`triodocs.org` (and nothing else) for it, and the agents are told to look settings up there before navigating.
Through the sandbox's network proxy the 640 KB search index arrived cut short (IncompleteRead), so pages are fetched
gzipped, a plain body cut short is completed with Range requests, and failing that a running harness daemon, outside
the sandbox, fetches it.

`th logs` reads the installed app's logs by name, as entries; where and how the app keeps each one is
`harness/applogs.py`'s business, and nothing that calls it deals with files or stores:
- `trio`: Trio's own log, debug lines included, with the watch's lines under categories `Watch/…`.
- `tandem`: TandemKit's info, warnings and errors (its debug lines go to the system log only: `th oslog`).
- `device`: the device log, every pump and CGM driver's entries, as `[driver/type] message`. TandemKit's lines are in
  it too; the pump's serial they are filed under is not printed.
- `watch`: the Watch app's log, as far as the watch has sent it to the phone.

Loop has `tandem` and `device`. Each log reaches back about two days. A line the app keeps in two places (TandemKit's
are in the device log too) shows once, under the first log that has it; a line the app logged twice shows twice. It
filters with `--grep REGEX [-i]`,
`--since 10m|2h|<ISO time>` and `--level warning`, prints the last `-n` entries (default 200; multi-line entries stay
whole, `all` merges by time), gives each log's entry count and span with `--summary`, and writes each log as text into
the run's `logs/` with `--save`. It works the same on the simulator and the phone, and through the target's daemon when
one runs, so the sandboxed web UI/CI agent can use it (restart a daemon started before this command existed). The web
UI's log pane follows the same logs live. Logs from the phone may hold real device data: keep them out of reports and
PRs.

`th oref` forces one Trio oref cycle (the home screen's pull-down: glucose, oref's determination, the enactment) and
checks from Trio's log that it went all the way through, with TandemKit's lines of the same window alongside; exit 1
names the stage that failed (`harness/oref.py`, `th oref --help`). It is named for the algorithm, not "loop", so it is
not taken for the Loop app.

`th db` reads and changes the app's local database, its Core Data SQLite store on the simulator (Trio's
`Library/Application Support/TrioCoreDataPersistentContainer.sqlite`, Loop's `Model.sqlite` in its app group; `--store`
picks another, e.g. Loop's `DeviceLog/Storage.sqlite`): `tables`, `schema ZTABLE`, `query "SELECT …"` (read-only) and
`exec "UPDATE …"`, which terminates the app, copies the store into the run's `db/` before the run's first change, runs the
SQL in one transaction, records a run step and relaunches the app. For states the simulators cannot produce (e.g. a bolus
programmed on the pump). The web UI/CI agent's sandbox may read and write only that app's simulator containers
(`ci/claude-sandbox.py` looks them up when it writes the settings, after the install).

More debugging (`harness/appdebug.py`; simulator and rooted-vnc, through the daemon so the sandboxed agent can use them):
- `th oslog [--since 10m] [--grep RE -i] [--level debug] [--subsystem S] [--all] [--save]`: the system log of the app's
  process, its frameworks included (TandemKit, LoopKit); Apple's own subsystems only with `--all`. Simulator: `log show`
  over its store (minutes on a small Mac); `--stream 30` records 30 s live with debug messages, and `--enable-debug`
  makes the store keep the app's and TandemKit's debug messages. Phone: a `.logarchive` collected over USB.
- `th crashes [--since 1d] [--save]`: the app's crash reports since the run started, summarised (exception, termination
  reason, crashed thread). `--save` copies them into the run's `crashes/` with Mac/phone identifiers removed, one step each;
  `trio-test-e2e`, the CI job and the web UI do that after their app sessions. Simulator crashes come from this Mac's
  `~/Library/Logs/DiagnosticReports`, the phone's from `pymobiledevice3 crash pull`.
- `th files ls [dir]` / `th files cat <path> [--save]`: the app's `Documents/` (Trio's OpenAPS JSON state such as
  `monitor/iob.json`, `settings/profile.json`; property lists print as JSON).
- `th perf [--watch 120 --interval 5] [--save]`: pid, CPU %, resident and physical-footprint memory, threads; `--save`
  appends to the run's `perf.csv`. `--leaks` (simulator) runs `leaks`, slow, and on builds without get-task-allow it sees
  only read-only memory, so its count is a lower bound.

## PR reporting
`./trio-test-harness report pr <PR> [--artifact-url <link>] [--max-shots N]` posts a comment whose screenshots are uploaded
*into* the comment with `gh pr comment --attach` (gh ≥ 2.99; up to 50 files, evenly thinned when a run has more). No extra
repo or hosting. `--mode description` maintains a `<!-- trio-test-harness -->` section in the PR body instead.
`--body FILE` posts a comment written for the run in place of the generated one; each screenshot it shows as
`![caption](./screenshots/NNN.png)` is attached the same way. In CI, the "e2e comment (from an earlier run)" workflow
(`e2e-comment.yml`) posts an earlier e2e run's comment on a PR, and tests nothing. The comment is generated from that
run, as `post_comment` would have written it, unless `body` gives one:
`gh workflow run e2e-comment.yml -f pr=jwoglom/TandemKit#609 -f run_id=<run id> [-f app=loop] [-F body=@comment.md]`.
(`-F ...=@file` makes gh fail when the file is missing; `-f ...="$(cat comment.md)"` would send an empty body.)
The job always attaches the comment's markdown as `comment.md`, and fails when the comment was not posted, e.g. where
the trio-test-harness-runner App is not installed (nightscout).

## CI (GitHub Actions)
The e2e job runs `trio-test-e2e --mode simulator` on the self-hosted macOS workers (home-infra `macos-workers`). There
is a workflow per app and pump, started by hand from Actions ▸ its name ▸ Run workflow, and each has only the
inputs that pump has:

| | Pump Simulator + simulated CGM | faketandem | pod, an Omnipod DASH | pod, an Omnipod 5 |
|---|---|---|---|---|
| Trio | Trio e2e (simulator), `trio-e2e-simulator.yml` | Trio e2e (TandemKit), `trio-e2e-tandemkit.yml` | Trio e2e (DASH), `trio-e2e-dash.yml` | Trio e2e (O5), `trio-e2e-o5.yml` |
| Loop | Loop e2e (simulator), `loop-e2e-simulator.yml` | Loop e2e (TandemKit), `loop-e2e-tandemkit.yml` | Loop e2e (DASH), `loop-e2e-dash.yml` | Loop e2e (O5), `loop-e2e-o5.yml` |

All eight call one job, `.github/workflows/e2e.yml`, with the app and the pump fixed. `ci/workflows.py` writes the
eight files; change an input there and run it
(`tests/test_workflows.py` fails when the files and the script disagree). The TandemKit workflows add `pump_setup`,
`pump_scenario`, `pump_scenarios` and `faketandem_ref` and always build Debug; the DASH and O5 ones add `pump_setup`
and `pod_ref`; the simulator ones have neither. Trio's simulator and TandemKit ones have `cgm` (`simulator`, `libre3` or `g7`,
see "FreeStyle Libre 3 on libre3sim" and "Dexcom G7 on g7sim"). Trio's all have `nightscout`. The app's own PR or branch is the input `trio` in Trio's workflows and
`loop` in Loop's. Left blank it is the branch for the pump (`REF_DEFAULTS` in `ci/workflows.py`):

| blank means | simulator | TandemKit | DASH, O5 |
|---|---|---|---|
| Trio | `dev`, or the branch that has the submodule PR's submodule | `feat/tandem` | `dev`, or the branch that has the submodule PR's submodule |
| Loop | `feat/tandem-closed-beta`, or the branch that has the submodule PR's submodule | `feat/tandem-next-dev` | `next-dev`, whose OmnipodKit talks to a pod |

A ninth workflow, `e2e-comment.yml`, posts an earlier run's comment (see "PR reporting").

`e2e.yml` is also a workflow of its own, **Combined e2e**: started by hand it is every app and pump in one form, with
all the parameters (`app` and `pump` beside everything in the table below). It is the workflow there was before the
eight, under the same file name, so what started runs then still does (`gh workflow run e2e.yml -f app=loop
-f pump=faketandem …`, a script, another repo's tooling), with two changes. `comment_on_run` and `comment_body` are gone
(`e2e-comment.yml` does that, with `pr` and `run_id`). And the settings that rarely change are one input,
`build_options`, since GitHub allows 25 inputs: a JSON object, `{}` (every default) unless given:

```
gh workflow run e2e.yml -R jwoglom/trio-test-harness -f trio=dev -f pump=pod-o5 \
  -f build_options='{"xcode": "26.2", "pod_ref": "my-branch"}'
```

| Key | Default |
|---|---|
| `xcode` | `27.0` (or `26.2`) |
| `sim_device`, `sim_runtime` | `iPhone 17`, the newest installed |
| `watch_model` | `TH_WATCH_SIM_DEVICE`, 46mm |
| `faketandem_ref`, `pod_ref` | the emulator's `main`; an error in a run without that pump |
| `libre3sim_ref`, `g7sim_ref` | the pinned commit; an error without `cgm=libre3`, `cgm=g7`. Only here: the app's workflows have no field for them |

An unknown key or a bad value fails the job's first step (`harness/buildoptions.py`; a new setting of this kind is a new
key there). The eight keep a field for each of theirs and pack them into `build_options` for the job. A blank
branch there is the harness's own default (`dev`; Loop: `feat/tandem-closed-beta`), not the pump's.
`./trio-test-ci --combined` starts it. GitHub starts only workflows whose file is on the default branch, so of all
these it is the one a harness branch can be tried with before it is merged: `./trio-test-ci <PR> --combined --ref
<branch>` runs that branch's job.

Moving a caller from Combined e2e to an app's and pump's own workflow:

| On `e2e.yml` | On the app's and pump's workflow |
|---|---|
| `-f app=trio\|loop -f pump=simulator\|faketandem\|pod-dash\|pod-o5` | the workflow itself: `<trio\|loop>-e2e-<simulator\|tandemkit\|dash\|o5>.yml`. Neither is an input there, and GitHub refuses an input a workflow does not declare |
| `-f trio=<PR or branch>` | `-f trio=…` in Trio's workflows, `-f loop=…` in Loop's |
| `-f pump_setup=…` | the TandemKit, DASH and O5 workflows only |
| `-f pump_scenario=… -f pump_scenarios=…` | the TandemKit workflows only |
| `-f build_options='{"xcode": …}'` | a field each: `-f xcode=… -f sim_device=… -f sim_runtime=… -f watch_model=…`, `-f faketandem_ref=…` in the TandemKit workflows, `-f pod_ref=…` in the DASH and O5 ones |
| `-f cgm=libre3\|g7` | Trio's simulator and TandemKit workflows only |
| `-f nightscout=true` | Trio's workflows only |
| `-f configuration=…` with faketandem | not an input of the TandemKit workflows, which build Debug |
| `gh run list -w e2e.yml`, `…/actions/workflows/e2e.yml/dispatches` | the workflow's own file |
| every other input, the artifacts (`<app>-e2e-<run id>`, `report.html`, `comment.md`), the job's steps | the same |

`./trio-test-ci` keeps its flags (`--app`, `--pump`, …) and picks the file, so a caller that goes through it needs no
change.

From a laptop, `./trio-test-ci` picks the workflow from `--app` and `--pump` (Trio and the Pump Simulator by default),
triggers it with that workflow's options as flags (`./trio-test-ci --help`), prints the
run URL, then follows the run with `gh run watch` (live step progress; `--compact` for failed/relevant steps only) and
prints the job log once the run is done (GitHub publishes job logs only after completion). Ctrl-C stops following without cancelling; `./trio-test-ci --attach <run id>` resumes.

```
./trio-test-ci -s jwoglom/TandemKit#395 --comment
./trio-test-ci 1234 --model claude-opus-5-6 --effort xhigh
./trio-test-ci feat/tandem -s TandemKit@my-branch --instructions "check the bolus sheet"
./trio-test-ci -s jwoglom/TandemKit#609 --pump faketandem --pump-setup walk     # Trio e2e (TandemKit)
./trio-test-ci --app loop --pump pod-dash                                       # Loop e2e (DASH), on next-dev
```

Or with gh directly:

```
gh workflow run trio-e2e-simulator.yml -R jwoglom/trio-test-harness -f submodules=jwoglom/TandemKit#395 -f post_comment=true
gh workflow run trio-e2e-simulator.yml -R jwoglom/trio-test-harness -f trio=1234
gh workflow run trio-e2e-tandemkit.yml -R jwoglom/trio-test-harness -f trio=feat/tandem -f submodules="TandemKit@my-branch"
gh workflow run loop-e2e-o5.yml -R jwoglom/trio-test-harness -f pump_setup=walk
```

- **Trio PR or branch**: a PR link, `owner/repo#N`, a nightscout/Trio PR number, or a branch. Blank means `dev`,
  or, with a submodule PR, the Trio branch whose `.gitmodules` has that submodule.
  Branches: `feat/x` (nightscout/Trio's, even when origin is a fork with its own copy; origin's only when nightscout/Trio
  has no such branch), `upstream:feat/x` or `origin:feat/x` (a remote of the checkout, e.g. the fork's copy),
  `owner/repo:feat/x` (any GitHub repo); `@` works in place of `:`.
- **Submodules**: PR links / `owner/repo#N` and `NAME@branch` (or `owner/repo@branch`), space-separated.
- **The run's PR** (read into `pr.md`, and where a comment goes) is the Trio PR, else the first submodule PR.
  `ci/inputs.py` has the mapping onto `trio-test-e2e` flags.
- Also: build configuration, skip onboarding, fake CGM/pump, Claude model (`claude_model`, default `claude-sonnet-5-6`; free text; known IDs are in `harness/models.py`) and
  thinking level (`claude_effort`: `medium`, `high`, `xhigh`, or `default` for Claude Code's own), extra
  agent focus, agent time limit, post PR comment, simulator device/runtime, Xcode, and what the workflow's pump has:
  `pump_setup`, `pump_scenario`, `pump_scenarios` and `faketandem_ref` (see "Tandem pump on faketandem"), or
  `pump_setup` and `pod_ref` (see "Omnipod on the pod emulator"). Trio's: `nightscout` (see "Nightscout beside the
  simulator").
- Every run then has Claude Code exercise what the PR describes (headless, sandboxed; prompt in `ci/agent-prompt.md`,
  live progress in its step log via `ci/agent-stream.py`), and a separate review pass pick the relevant screenshots.
  When the agent's time limit is up, a hook (`ci/agent-deadline.py`) tells it after every tool call to wrap up and
  give its final answer, and `th wait` ends there. A session that has not answered 5 minutes later is stopped, and the
  run then has no findings (the web UI's job does the same).

Results: job summary (`ci/summary.py`), an artifact with the run (screenshots, `steps.jsonl`, `report.html`), `report.html`
on its own as an unzipped artifact (it embeds the screenshots), and optionally a PR comment from
`trio-test-harness-runner[bot]` (the App must be installed on the PR's owner; skipped otherwise). GitHub accepts
attachment uploads only from user tokens, so for PRs in jwoglom's repos the screenshots are uploaded with
`TRIO_TEST_HARNESS_USER_PAT` (a fine-grained PAT that can only reach this repo; the images therefore display for people
who can read it) and the App posts the comment. Elsewhere, or if the upload fails, the comment has step captions and a
link to the run instead.
Secrets: `TRIO_E2E_APP_ID`, `TRIO_E2E_APP_KEY` (App with Contents: read,
Pull requests: write) `ANTHROPIC_API_KEY`, and `TRIO_TEST_HARNESS_USER_PAT`. In CI the harness authenticates git with `TH_GIT_TOKEN` over
HTTPS instead of SSH (a token overrides `TH_GIT_PROTOCOL`), and uses the workers' git mirrors (`TH_GIT_MIRRORS`) and prebuilt WebDriverAgent
(`TH_WDA_PREBUILT`).

## Web UI (the CI job, on this Mac)
`./trio-test-harness webui` serves a page (default `http://127.0.0.1:8787`, open the printed `?token=` URL once) with the
workflow's options plus the target, **rooted-vnc** (the jailbroken iPhone, default) or **simulator**. A run goes through the
same stages as the e2e job (`e2e.yml`), but on this machine with its `harness.env`, `gh` login and `claude` login: `ci/inputs.py` →
`trio-test-e2e` → the sandboxed agent (`ci/agent-prompt.md`, or `ci/agent-prompt-rooted-vnc.md` +
`ci/agent-limits-rooted-vnc.md` for the phone) → the highlights review → `report.html`, shown in the page with the live log
and the agent's findings. Nothing goes to GitHub until you press **Post PR comment** (it runs `th report pr` as you, so the
screenshots are attached inline); ticking "Post the PR comment when done" does it automatically.

- One job at a time; a job first waits until its target is free: `th busy` shows the device lock that `trio-test-e2e`
  holds for its run and a web UI job for its agent step (`harness/busy.py`). The OS frees it when the holder exits, so it
  is never stale, and it is the only signal: process lists are not (an idle `claude ./trio-test-e2e ...` session is not a run).
- The agent gets `TH_RUN=<run dir>`, so its screenshots stay in its run even if another session moves `runs/.current`.
  The harness daemon is started for the agent if none is running, and stopped afterwards only if the web UI started it.
- Builds use `TRIO_REPO` from `harness.env` like any local `trio-test-e2e` run (PR checkouts leave it on a detached HEAD).
- Job state: `runs/.webui/<job>/` (`job.json`, `log.txt`). The server binds to 127.0.0.1 and wants the token (a
  SameSite=Strict cookie) because it can build, drive the phone and comment as you. `--token`/`-p <token>` sets the token
  instead of the random one. `--host 0.0.0.0` (or
  `TH_WEBUI_HOST=0.0.0.0` in `harness.env`; `--port`/`TH_WEBUI_PORT` likewise) makes it reachable from other machines,
  still behind the token; it then prints the LAN URL too. Plain HTTP, so keep it to a network you trust.

**Continue** (a finished job's page, `harness/handoff.py`) carries the run past the sandboxed agent:
- **Continue conversation**: `claude --resume <agent session> --fork-session --remote-control` on this Mac, outside the
  sandbox (the agent's `claude -p` gets a known `--session-id`; older jobs are matched by their prompt). The copy keeps
  everything the agent saw and can edit, commit, push, rebuild and re-test. You drive it at the claude.ai/code link the page
  shows, or in the Claude app. It runs detached in a pseudo-terminal (`harness/ptyrun.py`), so it outlives a web UI restart
  until **Stop** is pressed. The permission mode is picked on the page (auto by default).
- **Make repo copy** (on by default): a git worktree of `TRIO_REPO` at `runs/.worktrees/<run>`, with each submodule a
  worktree of the checkout's own submodule repo at the tested commit (no downloads, about 15 s). Other runs can keep using
  the shared checkout. In the copy (or, unticked, in the shared checkout, only while it is still at the tested commits), Trio
  and every overridden submodule get a local branch named after the tested branch, tracking it on a matching remote (added if
  missing). If that name is taken, the branch is `th/<run>-<n>/<branch>`. **Remove copy** refuses while anything is
  uncommitted and keeps the branches.
- **Start cloud session**: `claude --cloud` from a one-commit checkout of the PR's head branch (the repository under test),
  with the findings and every repo, branch and commit the run built in its first message. It is one repo, gets no transcript
  or screenshots, and cannot build iOS apps.
- **Send findings to that session**: shown when the PR description links the claude.ai/code session that wrote it;
  `claude -p … --cloud <session>` queues the findings there.

State: `runs/.webui/<job>/continue-<n>/` (`meta.json`, `terminal.log`, `system-prompt.md` or `prompt.md`).

### The same job without the page (`th job run`)
`./trio-test-harness job run` runs one web UI job from the command line and waits for it, for a program that starts
runs on this Mac (osaid-review's local runs) or a person who wants the whole job without the page:

```
./trio-test-harness job run -f submodules=jwoglom/TandemKit#395 -f pump=faketandem -f pump_setup=walk
./trio-test-harness job run -f app=loop -f trio=next-dev -f pump=pod-dash --output /tmp/th-out
./trio-test-harness job run -f trio=1234 --target rooted-vnc
```

- **Inputs** are `-f NAME=VALUE`, named as Combined e2e's (`e2e.yml`; `INPUTS` in `harness/jobrun.py`). A name the job
  does not declare is refused, as GitHub refuses one, so `-f loop=…` (the Loop workflows' own name) is `-f trio=…` here.
  Booleans are `true`/`false`, `pump_scenario=none` and `watch_model=default` mean blank, and `-f xcode=26.2` means
  `/Applications/Xcode_26.2.app`, as in the workflow. The rules are the web UI's (`Manager.validate`, `ci/inputs.py`).
- **`--target`**: `simulator` (the default, as in CI; `TH_TARGET` is not read) or `rooted-vnc`.
- **The job** is an ordinary web UI job in `runs/.webui/<job>/`: it waits for the device as one does, the web UI lists it
  (after the web UI next starts) and can Continue it, and a web UI started meanwhile leaves it alone while it runs.
  Nothing goes to GitHub unless `-f post_comment=true`.
- **Ending**: it prints `job: <dir>` first and `run: <dir>` at the end, and exits 0 only when the job passed. SIGTERM or
  SIGINT (to it, or to its process group) cancels the job, as the web UI's Cancel does.
- **`--output DIR`** gets, while the job runs, `steps.json`: `{"steps": [{"name", "status", "conclusion"}]}`, the job's
  stages named as the CI job's steps (with trio-test-e2e's own stages, checkout, build and so on, after its step;
  `status` queued, in_progress or completed; `conclusion` success, failure, skipped, cancelled or null). At the end, as
  far as the run got, what the CI job uploads, in the same shapes and as real copies: `<app>-e2e-<digits>/` (the run
  directory, hidden files left out as upload-artifact does; the digits are the job id's), `report.html` and
  `comment.md` (written as CI's "Comment markdown" step does, with no screenshot upload). Each top-level file is one
  artifact holding that file, and each directory one holding its files.

Only Trio's simulator CGM/pump and made-up values are used. Reports must not contain real health data, device identifiers,
Apple IDs or tokens. Nothing here is medical advice; Trio builds produced by the harness are for testing only.
