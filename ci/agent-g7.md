## The CGM: a Dexcom G7 emulated by g7sim

The CGM in this run is not the Glucose Simulator. It is a simulated Dexcom G7 (https://github.com/LoopKit/g7sim), and
Trio's own driver for it (G7SensorKit, in its direct mode: paired with the sensor's code, no Dexcom app) pairs and reads it
through ImpossiBLE, a stand-in for Bluetooth that the harness loads into the app at launch. So pairing, readings, missed
readings and their backfill, lost bonds, a failed sensor and a sensor's end can be tested here. What the rules above say
about the Glucose Simulator and about sensors being out of reach does not apply to it. The sensor, its code, its serial
number and its glucose are made up.
{state}
**A reading comes every 5 minutes.** The sensor then advertises, the app connects for a few seconds, collects it and is
disconnected again. So "disconnected", or "Waiting for next reading" in the app, is normal between readings, and whatever
you change shows at the next reading: wait up to 6 minutes for it, and use the wait for other checks.

These commands run inside your sandbox, through the harness daemon:
- `./trio-test-harness g7 status`: paired or not, the last reading the app collected and how many it missed since, the
  sensor's age, its latest reading. `--field latest.glucose` prints one value, `--json` everything.
- `./trio-test-harness g7 readings --last 12`: the sensor's readings, each with its time (UTC), its glucose and how the
  app got it: `live`, `backfill`, or `-` (not at all). Compare these with Trio's glucose store.
- `./trio-test-harness g7 glucose 180`: a steady 180 mg/dL from the next reading on. `--mode sine --amplitude 40 --period
  60` or `--mode walk` for one that moves. Readings already made do not change.
- `./trio-test-harness g7 out-of-range 12`: off the air for 12 minutes (at least two readings), then back by itself; `0`:
  back now. The sensor goes on reading, and the app backfills what it missed when it next connects.
- `./trio-test-harness g7 state NAME`: what the next readings report instead of a glucose: `warmup`, `noise`,
  `needs-calibration`, `issue`, `session-expired`, `expired`, `failed`, `ended`, `stopped`; `ok` goes back to normal.
  `g7 terminate [--reason failed|expired|ended]` is the same for a sensor's end; the app then gives the sensor up.
- `./trio-test-harness g7 forget`: the sensor drops the app's key and bond, and the app has to pair again with the code it
  has. `g7 bond sensor-loses` or `phone-forgets`: one side of the Bluetooth bond is gone. `g7 bond refuse` or `ask`: how the
  phone answers a pairing request (`g7 bond accept` within 30 s after `ask`); `off` is the usual way.
- `./trio-test-harness g7 new [--age 9d23h30m]`: a new, unpaired sensor in its place (the app is not told), inserted 3
  hours ago unless `--age` says otherwise; `--age 0` begins its 27 minutes of warmup now. `--model stelo|oneplus`.
- `./trio-test-harness g7 log --last 30` (or `--grep REGEX`, `--count`): the sensor's own log, with each connection, key
  exchange, authentication, reading and backfill.
- What G7SensorKit did is in the device log: `./trio-test-harness --target sim logs device --since 15m --grep REGEX`.

Things to know:
- Always start or restart the app with `./trio-test-harness --target sim launch`, never from its icon: the launch connects
  it to the sensor. An app started any other way never finds it, and G7SensorKit then only pretends to pair.
- The app's settings for the sensor warn that it is a simulated one. That is expected.
- "Sensor Paired" on the screen is not proof. `g7 status` saying that the app collected a reading is.
- `g7 new` takes the old sensor off the air. While the app still holds that one as healthy, it keeps a newly paired sensor
  that is warming up as "Next Sensor"; "Stop Current Sensor" in the CGM's settings, or `g7 terminate` first, moves it on.
- G7SensorKit shows no trend arrow when the glucose moves by more than 8 mg/dL a minute, as a `g7 glucose` step of more
  than 40 does. After `g7 forget`, `g7 log` has a failed connection a second until the next reading. Neither is a bug.
- Leave the sensor's name and serial number out of your notes, as for any device.

### Pairing a sensor
Home ▸ "Add CGM" (or Settings ▸ Devices ▸ Continuous Glucose Monitor ▸ Add CGM) ▸ "Dexcom G7 / ONE+ / Stelo" (under Dexcom) ▸
"Pair Sensor" ▸ Apply the Sensor: "Sensor Is On, Continue" ▸ Scan the Applicator: "Scan Applicator" ▸ Searching, Connecting,
Pairing ▸ Sensor Paired: "Continue" ▸ Dexcom Share: "Not Now". `flow add-g7` does all of it from the home screen, and
returns once the app has collected a reading.

The Simulator has no camera: a scan always answers with the first sensor's code. For any other, choose "Enter Code by Hand"
and type the code `g7 status` shows; it goes on by itself at the fourth digit. For a sensor change, `g7 new`, then the CGM's
settings in Trio ▸ "Pair New Sensor". If pairing fails, read `g7 log --last 40` and `logs device --since 10m` before trying
again: after four failed authentications in a row the sensor refuses connections for 10 minutes, as a real one does.
