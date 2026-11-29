## The pump: an {pod_type} pod emulated by pod

The pump in this run is not the Pump Simulator. It is an {pod_type} pod emulated by pod
(https://github.com/LoopKit/pod), and the app's own Omnipod driver (OmnipodKit) talks to it through ImpossiBLE, a
stand-in for Bluetooth that the harness loads into the app at launch. So, for this pump, pairing, priming, the pod's
setup and settings screens, and every command the driver sends the pod can be tested here. What the rules above say
about the Pump Simulator and Bluetooth does not apply to it. Every value is made up: the pod's id, lot number and keys
are the emulator's.
`pr.md` says how the pod was set up for this run ("Pump:" line). These commands run inside your sandbox, through the
harness daemon:
- `./trio-test-harness pod status`: what the pod holds now. That covers whether it is paired and connected, how far
  its activation got (Initial, Pairing completed, Priming, Inserting cannula, Running), its reservoir, the insulin it
  has delivered, its age, whether basal, a temp basal or a bolus is running, its alerts and its fault. `--json` gives
  everything, `--field delivered` (or `paired`, `progress`, `bolusActive`, `tempBasalActive`, `fault`, `alerts`) one
  value.
- `./trio-test-harness pod log --last 30` (or `--grep REGEX`): the pod's own log of the controller's HELLO, the pairing
  rounds and each command it received. `--supervisor` shows only when the pod was started, restarted or replaced.
- What the driver did is in the device log: `./trio-test-harness --target sim logs device --since 10m` (or `--grep`).
  For Trio, `logs trio` shows what Trio made of it.

Things to know:
- Always start or restart the app with `./trio-test-harness --target sim launch`, never from its icon: the launch
  loads ImpossiBLE into the app. An app started any other way has no Bluetooth stand-in, and OmnipodKit then **mocks**
  the pod: its screens work, every command "succeeds", and the pod hears none of it. If `pod status` does not change
  after something the app says it did, that is the first thing to check (`pod log --grep "connected"`).
- The pod is the judge of what was delivered. After each dose in the app (a bolus, a temp basal, a suspend, a resume),
  compare the app's screen with `pod status`, and say in your note what you compared.
- A bolus in the app asks for Face ID: `./trio-test-harness faceid match` answers it.
- The pod works at a real pod's pace: priming takes about a minute, inserting the cannula about ten seconds, and a
  bolus about 40 seconds per unit. Wait with `wait --until "pod status --field bolusActive" --matches false`.
- A running pod hangs up after 3 minutes without a command, as some DASH pods do, and the app connects again for its
  next command. "not connected" in `pod status` between commands is normal.
- Slide buttons (Insert Cannula, Deactivate Pod) take a drag along the track, from the round thumb at its left end to
  its right end: `./trio-test-harness drag X1 Y X2 Y --hold 0.3`, with the coordinates from a screenshot.
- The pod's setup, for a first pod and for every pod change, is the walk under "Pairing a pod" below.

### Pod-side events cookbook
Each prints what it did and the pod's status after it:
- Low reservoir: `pod reservoir 8` (units; below the app's Low Reservoir setting to see its alert, `pod reservoir 0`
  for an empty pod). The pod reports 50 U or more only as "50+".
- Pod age: `pod age 71h30m` (also `79h`, `3d`). A pod expires at 72 hours and stops at 80: past 80 h it faults with
  0x1C at the app's next command. Set the age, then make the app talk to the pod (a status read from its settings
  screen) and check the expiry reminders and the "Pod Expired" state.
- Alerts the pod raises itself: `pod alerts low-reservoir`, `pod alerts expiration-reminder suspend-expired`,
  `pod alerts clear` (slots: auto-off, shutdown-imminent, expiration-reminder, low-reservoir, suspended-reminder,
  suspend-expired, expired).
- A fault: `pod fault occlusion` (0x14), `pod fault empty-reservoir` (0x18), `pod fault expired` (0x1C),
  `pod fault reset` (0x34, a reset pod: no fault time, nothing delivered), or any code (`pod fault 0x31`). Delivery
  stops, a bolus in progress is cut short, and the pod reports what was left undelivered. The app hears of it at its
  next command, or from the pod's advertisement while it is in the background. A fault is final to the app:
  `pod fault clear` clears it on the pod, but relaunch the app before testing another fault. After a fault the app
  wants the pod deactivated and a new one paired.
- An unacknowledged command: `pod crash after` makes the pod crash right after it has carried out the app's next
  command, so the answer is lost; `pod crash before` crashes it before the command is carried out. The pod is back
  with its state within two seconds. Send the command from the app (a bolus), then check how the app resolves what
  it could not confirm, against `pod status --field delivered`.
- A pod that does not hear: `pod ignore 2` leaves the next 2 messages unanswered with the link up. A pod that drops
  the link: `pod hangup 1` (hangs up on the next message without answering) or `pod hangup 1 --after-answering`. A pod
  that will not connect: `pod fail-connects 3` (the next 3 connects get no service discovery, then a hang-up).
- A pod change: deactivate the pod in the app (its settings screen ▸ Deactivate Pod, then the slide button). The
  deactivated pod goes away and a new, unpaired pod of the same type takes its place within a couple of seconds
  (`pod log --supervisor` shows it, `pod status` says "not paired yet"). Then pair it as below.
- A pod lost without deactivating it (thrown away, or the app's "Discard Pod" after it could not reach the pod):
  `pod new` replaces the pod with a new, unpaired one. The app is not told.
`daemon stop|start` and `pod start|stop` are refused here, because nothing started in this sandbox could replace what
the job started outside it; the commands above are all the pod needs.

### Pairing a pod
1. Trio: Home ▸ "Add pump" (or Settings ▸ Devices ▸ Insulin Pump ▸ Add Pump) ▸ "Omnipod" (under Insulet). Loop:
   "Add Pump" on the status screen (or Settings) ▸ "Omnipod". For a pod change the app is already there: its pod
   settings screen ▸ "Pair Pod".
2. A first setup shows Pod Setup (Continue), Expiration Reminder (Next), Low Reservoir (Next) and Insulin Type
   (Continue), then Pod Type: choose **{pod_type}**, then "Confirm Pod Type". Be sure of the type: with the wrong one
   the app never finds this pod.
3. Pair Pod: tap "Pair Pod". The button reads "Pairing..." and then "Priming..." for about a minute (`pod status`
   moves from Initial to Pairing completed to Priming completed), then "Continue".
4. Attach Pod: "Continue", then "Confirm" in the alert that asks whether the pod is attached.
5. Insert Cannula: drag the slide button ("Slide to Insert Cannula") to its right end; about ten seconds of
   "Inserting...", then "Continue".
6. Check Cannula: "Yes". Setup Complete: "Finish Setup".
7. Afterwards, check: `pod status` shows the pod paired and Running with basal running; the app's home screen shows
   the pod (its reservoir as "50+ U", its age); the app's pod settings screen shows its expiry and insulin delivery.
Take a screenshot of every screen. If a step fails, take a screenshot, read `pod log --last 40` and
`logs device --since 10m`, write a note, and try that step once more ("Retry"). `flow add-pod` does steps 1 to 6 by
itself from the home screen when the PR is not about the setup.
