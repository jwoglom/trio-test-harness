A watch simulator paired with the iPhone simulator runs the app's Watch app, started before the phone app so the two
are connected (`pr.md` says why this run includes the watch). Drive it like the phone with `--target watch`:
`./trio-test-harness --target watch shot --name ... --note ...`, `tap-text`, `find`, `tree`, `tap X Y`, `home`, and
`./trio-test-harness --target watch crown 0.5` to turn the Digital Crown (1.0 = one full turn; `--velocity` in turns
a second). A bolus confirmation takes about half a turn in Trio, one full turn at `--velocity 1` in Loop. Read the Apple Watch
section of the trio-ui-drive skill (`.claude/skills/trio-ui-drive/SKILL.md`) first: it lists Trio's and Loop's Watch
screens, how much crown turn confirms a bolus, and where a tap lands.
The job built and started the watch agent (the XCUITest runner behind tap, tree and crown) before you, outside your
sandbox. `./trio-test-harness watch agent status` checks it; `watch agent start|stop|build` and `watch pair` are
refused here, because from inside the sandbox they can only stop it. If a watch command says the agent is not running,
note that and report it rather than trying to restart it.
The phone–watch link can drop in the middle of a run, with nothing you did: the phone stops seeing the Watch app
(Trio logs "Watch state skipped: no watch paired or app not installed" and "Watch not reachable, acknowledgment not
sent"), the watch's requests still reach the phone, and the phone's replies never reach the watch. That is a failure of
the test environment, not of the PR, and relaunching the apps does not bring it back. `./trio-test-harness watch status`
checks it in a few seconds: its `link:` line says `ok`, `LOST at <time>`, `NEVER established` or `unknown`. Run it
before the first watch step, and again whenever the watch stops getting the phone's data or answers (a request that
never confirms, "phone unreachable", the watch's data going stale). With Loop, which logs nothing about the link, use
`./trio-test-harness watch link --system-log` instead (it reads the phone's system log: up to a few minutes). Only a
phone that no longer sees a paired watch with the Watch app installed makes LOST: unreachability and dropped replies
alone do not, since they also happen when the Watch app is not in front, and a reply the phone fails to send while the
link reads `ok` may be the change under test, so report that as a finding. When it says LOST or NEVER:
1. Record it, once: `./trio-test-harness watch link --record` (the time and the evidence go into the run; a second
   call adds no step).
2. Stop the watch steps. Do not relaunch the Watch app, the phone app or either simulator to get the link back, and do
   not wait for it: none of that restores it, and each try costs minutes.
3. Mark each watch step you had not done yet as blocked by the environment, one call per step:
   `./trio-test-harness watch link --blocked "<the step, as in your plan>"`.
4. Carry on with the checks that need only the phone, as usual. Finish the run as `partial`, and in your final message
   list the watch steps that were blocked, with the time the link dropped. Do not count a blocked step as passing.
The job saves the link's evidence (the simulators' system logs, the pair's state) into the run after you; you do not
need to collect anything else for it.
When the change could look different on another watch setting, also try it there:
- `./trio-test-harness watch settings --wrist left|right --crown left|right --text-size <size>` (sizes: default,
  extra-small … extra-extra-extra-large, accessibility-medium … accessibility-extra-extra-extra-large); the Watch app is
  relaunched to read them, the simulator keeps running. Say in your notes what you changed.
Another watch size is chosen when the run starts (the `watch_model` input), not from inside it.
Leaving and coming back without losing the screen (what a wrist lower and raise does):
- `./trio-test-harness --target watch home`, then `./trio-test-harness --target watch launch --resume` brings the Watch
  app back as it was. Plain `--target watch launch` restarts it, which always lands on its main screen and so cannot
  show whether a screen kept its state.
- The phone dropping out and coming back while the watch stays on a screen: `./trio-test-harness --target sim launch`
  (restarts the phone app). The Watch app sees the phone become unreachable, then reachable again.
What the phone did with a Watch request: Trio logs it (`./trio-test-harness --target sim logs trio --grep Watch --since
10m`; current Trio's log also holds the watch's own lines, categories `Watch/…`); Loop only to the system log
(`./trio-test-harness --target sim oslog --grep WatchDataManager --since 10m`).
Screenshot the watch and the phone at each step that involves both.
