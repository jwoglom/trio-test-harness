---
name: trio-fake-devices
description: Configure Trio's fake devices — the Glucose Simulator CGM and the Pump Simulator, a Tandem Mobi emulated by faketandem, an Omnipod DASH / Omnipod 5 emulated by pod, or a FreeStyle Libre 3 (libre3sim) or Dexcom G7 (g7sim) emulated as the CGM — on the simulator or the phone via the home-screen "Add CGM" / "Add pump" shortcuts, and verify readings appear. Use when asked to add a fake CGM/pump, set up simulators in Trio, test the Tandem pump's setup or driver (TandemKit) or the Omnipod's (OmnipodKit: pairing, pod changes, faults, alerts) without a pump, or when a test needs glucose data and a pump.
---

# trio-fake-devices

`cd ~/repos/trio-test-harness`; Trio must be on its home screen (see `trio-launch`).

Automated: `th --target <sim|rooted-vnc|iphone-usb> flow add-cgm-sim` then `th --target <sim|rooted-vnc|iphone-usb> flow add-pump-sim`
(both use the home shortcuts when no device is configured, else Settings ▸ Devices). Then
`th shot --name home-with-devices`: expect a glucose bubble (e.g. 77–120 mg/dL, wave pattern) and "200 U / 100 %".

Manual (what the flows do):
1. Tap the **CGM icon** above "Add CGM" (icons, not labels: sim ≈ (603,406) px on iPhone 17; phone ≈ (414,242)).
2. In the "Add CGM" sheet pick **Glucose Simulator** (section Simulator, at the bottom): sim `th tap-text "Glucose Simulator" --exact`
   scrolls to it via WDA; phone: swipe up inside the list (`th swipe 414 1500 414 400`) twice, then `th tap-text`.
   Never swipe on the sheet header — that dismisses it. Close the simulator settings sheet with **Close**.
3. Tap the **pump icon** above "Add pump" → **Pump Simulator** → status page → **Done**.
Danger: the CGM settings sheet ends with a red **Delete CGM**; a stray tap there needs **Cancel**.
Tuning: Glucose Simulator sheet (tap the glucose bubble) has Center Value, Amplitude, Noise, stale values, scenarios;
on the sim the same keys are UserDefaults (`th sim defaults GlucoseSimulator_CenterValue 150`).

Loop (`th --app loop flow add-cgm-sim` / `add-pump-sim`): the HUD at the top shows "Add CGM" / "Add Pump"; each opens
an action sheet of that title, where **CGM Simulator** / **Pump Simulator** are set up at once, with no screens (on a
retry the flows go through Settings, the toolbar's last icon, and close it with **Done**). A new CGM Simulator has no
glucose model, so no readings: on the simulator `trio-test-e2e` writes a sine curve (110 ± 20 mg/dL) into its state and
relaunches Loop; by hand, tap the glucose HUD ▸ Simulator Settings ▸ Model (Constant asks for one value).

## Tandem pump on faketandem (simulator)

For TandemKit itself (pairing, its setup and settings screens, what the driver reads from and sends to the pump),
the pump can be a Tandem Mobi emulated by faketandem instead of the Pump Simulator. The app has to be a virtual-pump
build: `trio-test-e2e --mode simulator --pump faketandem [--pump-setup preseed|walk] [--pump-scenario recent-doses|a,b,c|auto]
[--faketandem-ref REF]` builds Trio with `TANDEMKIT_VIRTUAL_PUMP` (Debug only; its own DerivedData, `…-virtualpump`),
starts faketandem (built with Go from jwoglom/faketandem, `TH_FAKETANDEM_*`) and hands the app its address at every
launch. CI: the "Trio e2e (TandemKit)" / "Loop e2e (TandemKit)" workflows (`pump_setup`, `pump_scenario`,
`faketandem_ref`); `trio-test-ci --pump faketandem …`.
- `--pump-setup preseed` (default): the app starts with the pump paired. faketandem holds a long-term key, and the
  app's `PumpManagerState.plist` holds the driver's state after a pairing with it. Check with `th faketandem status`
  (connected, authenticated).
- `--pump-setup walk`: the pump is left for you to add. Trio: Home ▸ Add pump (or Settings ▸ Devices) ▸ **Tandem**,
  then TandemKit's setup (insulin type, sounds, pairing). faketandem waits at the double-tap step (`PairStep1`). When
  the app asks for the double tap, run `th faketandem pairing PairStep2`, and the app asks for the code, **123456**.
  With TandemKit#609, a **Load Pump History** step follows pairing.
- `--pump-scenario recent-doses`: the pump has 6 hours of use before the app connects. That is boluses from its screen
  and from an app (the last one stopped at 1.2 of 2 U), a 0% temp, a suspend and resume, a 150% temp still running,
  and about 3.2 U IOB on the pump. The other presets (README "Tandem pump on faketandem" describes each):
  `scheduled-basal` (basal alone), `pump-boluses` (pump-screen boluses only), `app-doses` (another app's boluses and
  temps, one still running), `suspended-now` (suspended when the app connects), `stopped-boluses` (the last bolus
  stopped at 0 U), `control-iq` (Control-IQ on; walk setup), `pump-profile-differs` (the pump's profile is not the
  app's), `day-of-use` (24 hours), and pump resets and clock changes in its history: `out-of-shelf-mode`,
  `pump-reset`, `reboot-kept-clock` and the `clock-*` presets (small and large, recorded and not; README table). Those
  last test how history is dated, so use them with `--pump-setup walk`: a preseeded driver reports none of the pump's
  past. They write a BasalDelivery record every 5 minutes at the rate in force. A JSON file works too (faketandem's
  README, "A pump already in use").
- `th faketandem status` shows what the pump holds. `history` lists its dose records. `pairing [STATE]` reads or sets
  the pairing step. `api METHOD PATH ['JSON']` makes the pump act on its own, for example
  `POST /api/state/bolus/start '{"units":1}'`, or `POST /api/state/filltubing/button '{"hold_seconds":3}'` to hold the
  pump's button at TandemKit's Fill Tubing step. `stop --save` keeps its state, history and logs in the run. These work
  from the sandboxed CI agent, through the sim daemon.
- TandemKit's feature flags (Control-IQ Support, off by default, gates its Control-IQ screens) are behind a triple tap
  on the pump image of its Feature Flags screen: `th flow tandem-feature-flag controlIQSupport [--off]` (trio-ui-drive).
- By hand: `th build --pr …` cannot make a virtual-pump build, so use `trio-test-e2e --pump faketandem`. Then
  `th faketandem start --setup preseed [--scenario …] --seed` and `th launch`.
- Restart the app only with `th launch`. Started from its icon, it has no faketandem address and reports Bluetooth as
  unsupported.

## Omnipod on the pod emulator (simulator)

For OmnipodKit (pairing and priming a pod, pod changes, the pod's settings screens, faults, alerts, lost commands), the
pump can be an Omnipod DASH or Omnipod 5 emulated by LoopKit/pod instead of the Pump Simulator:
`trio-test-e2e --mode simulator --pump pod-dash|pod-o5 [--pump-setup preseed|walk] [--pod-ref REF]`. The app is an
ordinary build (for `pod-o5`, with the emulator's Omnipod 5 registration data compiled into OmnipodKit for that build
only), launched with ImpossiBLE injected, which OmnipodKit finds and then talks to the pod instead of mocking one. The
checkout's OmnipodKit must have that check: Trio `dev` and LoopWorkspace `next-dev` do, and the run refuses a checkout
that does not. CI: the "Trio e2e (DASH)" / "(O5)" and "Loop e2e (DASH)" / "(O5)" workflows (`pump_setup`, `pod_ref`);
`trio-test-ci --pump pod-dash …`. README "Omnipod on the pod emulator" has the details.
- `--pump-setup preseed` (default): the smoke stage pairs, primes and starts the pod through the app's own setup
  (`th flow add-pod`; about two minutes, most of it priming). Check with `th pod status`: paired, Running, basal running.
- `--pump-setup walk`: pair it in the app. Home ▸ "Add pump" ▸ **Omnipod** (Loop: Add Pump ▸ Omnipod), Continue / Next
  through Pod Setup, Expiration Reminder, Low Reservoir and Insulin Type, choose the pod type (**Omnipod DASH** or
  **Omnipod 5**) and Confirm Pod Type, Pair Pod (pairing, then about a minute of priming), Continue, Attach Pod ▸
  Continue ▸ Confirm, drag the Insert Cannula slide button to its right end (`th drag X1 Y X2 Y --hold 0.3`), Continue,
  Check Cannula ▸ Yes, Finish Setup. `ci/agent-pod.md` ("Pairing a pod") has it step by step.
- `th pod status` shows what the pod holds (`--field paired|progress|delivered|bolusActive|fault`, `--json`); `th pod
  log` its own log. The pod is the judge of what was delivered: compare it with the app after each dose.
- The pod's side of a test: `th pod reservoir 8` (low reservoir; 0 = empty), `th pod age 71h30m` (expires at 72 h, stops
  at 80), `th pod alerts low-reservoir|clear`, `th pod fault occlusion|empty-reservoir|expired|0x31|clear` (a fault is
  final to the app: relaunch before testing another), `th pod crash before|after` (an unacknowledged command; the pod
  comes back with its state), `th pod ignore N`, `th pod hangup N [--after-answering]`, `th pod fail-connects N`.
- A pod change: Deactivate Pod in the app (a slide button too). The deactivated pod goes away and a new, unpaired pod
  of the same type takes its place by itself; pair it as above. `th pod new [--mode o5]` replaces the pod without the
  app being told (a pod thrown away, or the app's Discard Pod).
- By hand: `th build …` (add `--o5-data` for an Omnipod 5), `th install --reinstall`, `th pod start [--mode o5]`,
  `th launch --preseed-onboarding`, `th flow add-cgm-sim`, `th flow add-pod`; `th pod stop` when done.
- Restart the app only with `th launch`. Started from its icon it has no ImpossiBLE, and OmnipodKit then **mocks** the
  pod: every command seems to work and `th pod status` never changes.
- Nothing here has run on a Mac yet (docs/HANDOFF.md "Omnipod on the pod emulator" lists what to check first): look at
  the screenshots before trusting `flow add-pod`.

## FreeStyle Libre 3 on libre3sim (simulator, Trio)

For LibreLoop, or a CGM that reports every minute, the CGM can be a FreeStyle Libre 3 emulated by LoopKit/libre3sim:
`trio-test-e2e --mode simulator --cgm libre3` (or `trio-test-ci … --cgm libre3`), with the Pump Simulator or faketandem but
not a pod. README "FreeStyle Libre 3 on libre3sim" has the details, `ci/agent-libre3.md` the pairing step by step.
- The smoke stage pairs it through the app's screens (`th flow add-libre3`). Check with `th libre3 status`: paired, connected.
- `th libre3 glucose 180` (or `--mode sine|walk`), `disconnect`, `out-of-range 10`, `terminate`, `new [--age 13d20h]`, `log`.
- The sensor sends a reading a minute; LibreLoop passes on about every fifth (`th logs device --grep "forwarding|throttled"`),
  so a new value takes up to 6 minutes to show in Trio.
- By hand: `th libre3 start`, `th launch --preseed-onboarding`, `th flow add-libre3`, `th flow add-pump-sim`; `th libre3 stop`.
- Restart the app only with `th launch`. Started from its icon it never finds the sensor.

## Dexcom G7 on g7sim (simulator, Trio)

For G7SensorKit (pairing with a code, backfill, lost bonds, failed or expired sensors), the CGM can be a Dexcom G7 emulated
by LoopKit/g7sim: `trio-test-e2e --mode simulator --cgm g7` (or `trio-test-ci … --cgm g7`), with the Pump Simulator or
faketandem but not a pod. README "Dexcom G7 on g7sim" has the details, `ci/agent-g7.md` every command and the pairing.
- The smoke stage pairs it (`th flow add-g7`). Check with `th g7 status`: paired, and the last reading the app collected.
- A reading every 5 minutes, for which the app connects some seconds: "disconnected" in between is normal, and whatever you
  change shows at the next reading.
- `th g7 readings` lists the sensor's readings and how the app got each (live, backfill, not): compare with Trio's store.
- `th g7 glucose 180`, `out-of-range 12`, `state warmup|noise|issue|…|ok`, `terminate`, `forget`, `bond …`, `new`, `log`.
- After `new`, "Scan Applicator" does not find the sensor: "Enter Code by Hand", with the code `th g7 status` shows.
- By hand: `th g7 start`, `th launch --preseed-onboarding`, `th flow add-g7`, `th flow add-pump-sim`; `th g7 stop`.
- Restart the app only with `th launch`. Started from its icon, G7SensorKit only acts out the pairing.

## Nightscout (simulator, Trio)

For a PR about uploads or the Nightscout settings: `trio-test-e2e --mode simulator --nightscout` (with any pump; CI:
`trio-test-ci … --nightscout`) runs a real, empty Nightscout beside the simulator, and the smoke stage connects Trio to it
and turns uploading on. README "Nightscout beside the simulator" has the details; `ci/agent-nightscout.md` the recipes.
- `th nightscout status|entries|treatments|devicestatus|profile`: what it holds. Compare with Trio's own data (`th db`).
- `th nightscout requests [--path entries] [--status failed] [--bodies]`: every upload, duplicates included; Nightscout's
  database merges those (same time and type).
- `th nightscout fail --status 503|--refuse|--delay 70 [--for S|--count N] [--path entries]`, then `fail --clear`. Trio does
  not retry by itself: what failed goes up with the next upload of its kind, so wait for the next reading.
- `th nightscout open`: Nightscout's page in the simulator's Safari as a step of the run, then back to Trio.
- By hand: `th nightscout start` (the first time builds it; Node.js 20 or newer), `th launch`, `th nightscout connect`,
  `th nightscout stop`.
