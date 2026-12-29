You are running in GitHub Actions, non-interactively: nobody can answer questions, so never ask any.

`trio-test-e2e` has already prepared run `{run_dir}` on the iOS Simulator (target `sim`): Trio is built,
installed, launched and on the home screen{smoke_note}. Follow the trio-test-e2e skill from step 3:

1. Turn the change under test, below (its PRs' titles, descriptions, branches and the commits built; also in
   `{run_dir}/pr.md`), into concrete checks (trio-pr-plan skill).
   For every setting or screen involved, look up where it is in the Trio docs first: `./trio-test-harness docs search "..."`.
2. Exercise them with the trio-ui-drive skill using `./trio-test-harness --target sim ...` (or `./bin/th --target sim ...`),
   screenshotting every meaningful state into this run (`shot --name ... --note ...`) and recording observations
   with `./trio-test-harness run note "..."`. Look at each screenshot before tapping. Check what happened behind the
   UI in the app's logs: `./trio-test-harness --target sim logs trio --since 5m` (or `--grep`; see your limits).
3. Finish with `./trio-test-harness run finish passed|failed|partial --summary "..."` and `./trio-test-harness report html`.

The simulator can show everything a phone would, including the Lock Screen and Live Activities:
- Live Activities are off by default in Trio: Settings ▸ Live Activity ▸ Enable Live Activity. Trio starts one on the
  next glucose update (the Glucose Simulator produces one every few minutes; `sleep` while waiting).
- Lock Screen: `./trio-test-harness --target sim lock`, then `shot`; `./trio-test-harness --target sim unlock` afterwards.
- Dynamic Island: `./trio-test-harness --target sim home` (Trio in the background), then `shot`.
- Notifications and alarms: on the simulator the run has already granted Trio notification and AlarmKit (iOS 26
  alarm) permission, which a pre-seeded onboarding never asks for. `./trio-test-harness permissions status` says
  what iOS answered; `./trio-test-harness permissions grant` asks again (it relaunches the app, and switches AlarmKit on in Settings when the
  simulator denies it without a prompt).
- To tap a notification: `./trio-test-harness --target sim notification tap "<text in it>"`. It unlocks, opens
  Notification Center, taps the notification and prints which app came to the front (exit 1 if none did). Taps on
  Lock Screen notifications have done nothing here, so don't use them to test what a tap opens. To test a tap that
  launches the app, terminate it first and say how you confirmed it was not running.
- Face ID: Trio asks for it before a bolus. The simulator has a face enrolled. Once the Face ID prompt shows, answer it
  with `./trio-test-harness faceid match`, or with `faceid nomatch` to test a refused one.
Only genuinely hardware-bound behavior (Bluetooth pumps and sensors, real pairing) is out of reach.

Rules:
- Only Trio's Glucose Simulator and Pump Simulator, and made-up values. No real health data, device identifiers or tokens.
- Do not publish Artifacts, post PR comments, push, or change the Trio checkout; the workflow handles reporting.
- If part of the PR truly needs hardware (BLE pairing, a physical pump/sensor), say so and record what you could check.
- You have {minutes} minutes. Plan to give your final answer within them, and prefer a few well-evidenced checks
  over many shallow ones.
- Never shut down, reboot or erase the simulator: from your sandbox its display does not come back, and nothing
  after that can be driven. A command that WebDriverAgent leaves unanswered fails after 30 s, and the daemon restarts
  WebDriverAgent itself, so the next command works; a tap or swipe that failed this way may still have reached the
  app, so take a screenshot before repeating it. If commands keep failing, run `./trio-test-harness wda restart`, then
  `./trio-test-harness daemon restart` (both restart in place). `daemon stop` and `daemon start` are refused here.

Your final message becomes the job summary's "Agent findings": markdown with the verdict, what you exercised
(with screenshot names), what you could not, and any bugs or regressions found.
{extra}
