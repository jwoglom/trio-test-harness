## The CGM: a FreeStyle Libre 3 emulated by libre3sim

The CGM in this run is not the Glucose Simulator. It is a simulated FreeStyle Libre 3 sensor
(https://github.com/LoopKit/libre3sim), and Trio's own driver for it (LibreLoop) pairs and reads it through ImpossiBLE, a
stand-in for Bluetooth that the harness loads into the app at launch. So pairing, readings, missed readings, reconnects and
the sensor's end can be tested here. What the rules above say about the Glucose Simulator and about sensors being out of
reach does not apply to it. The sensor, its serial number and its glucose are made up.
{state}
These commands run inside your sandbox, through the harness daemon:
- `./trio-test-harness libre3 status`: paired or not, connected or not, its age, its glucose now. `--field connected` (or
  `glucose`, `lifeCount`, `hasAuthKey`) prints one value, `--json` everything.
- `./trio-test-harness libre3 glucose 180`: a steady 180 mg/dL from the sensor's next reading on. `--mode sine
  --amplitude 40 --period 60` or `--mode walk` for one that moves. Readings already made do not change.
- `./trio-test-harness libre3 disconnect`: drops the link once; the app should reconnect by itself.
  `libre3 out-of-range 10`: no link and no advertising for 10 minutes, after which the app backfills what it missed.
- `./trio-test-harness libre3 terminate [--reason terminated|replace|insertion-failure]`: ends the sensor early, for good.
  `libre3 new [--age 13d20h]`: a new, unpaired sensor in its place (the app is not told), worn for 3 hours unless `--age`
  says otherwise; `--age 0` is one still in its applicator, which the app's scan starts, with an hour of warmup.
- `./trio-test-harness libre3 log --last 30` (or `--grep REGEX`, `--count`): the sensor's own log, with each scan,
  connection, authorization and reading sent.
- What LibreLoop did is in the device log: `./trio-test-harness --target sim logs device --since 15m --grep REGEX`.

Things to know:
- Always start or restart the app with `./trio-test-harness --target sim launch`, never from its icon: the launch connects
  it to the sensor. An app started any other way never finds it.
- The sensor sends a reading every minute. LibreLoop passes one on to Trio only when at least 270 s have gone by since the
  last it passed on, so about one in five. Its log says `forwarding to Loop: ...` for that one and `throttled: ...` for the
  others. The home screen and Trio's glucose store therefore change about every 5 minutes, so wait up to 6 minutes for a
  new `libre3 glucose` value to show.
- After pairing and after a reconnect LibreLoop also backfills history (`forwarded N historical backfill samples`), so
  Trio's store then gains older readings at once.
- Leave the sensor's serial number and receiver ID out of your notes, as for any device.

### Pairing a sensor
Home ▸ "Add CGM" (or Settings ▸ Devices ▸ Continuous Glucose Monitor ▸ Add CGM) ▸ "FreeStyle Libre 3 / 3+" (under Abbott) ▸
Apply a new Sensor: "Next" ▸ Scan new Sensor: "Start pairing" ▸ the Pairing screen goes through its steps in some seconds,
to "Sensor ... paired" ▸ "Done". There is no scan to do by hand: in the Simulator the emulator answers for the sensor's NFC
tag. `libre3 status` then says paired and connected. `flow add-libre3` does all of it from the home screen. For a sensor
change, `libre3 new`, then the CGM's settings in Trio ▸ "Pair new sensor". If it fails, read `libre3 log --last 40` and
`logs device --since 10m` before trying again.
