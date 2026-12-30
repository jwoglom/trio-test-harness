---
name: trio-test-ci
description: Run the Trio (or Loop) e2e test on the self-hosted macOS workers through GitHub Actions instead of on this Mac — trigger the app's and pump's e2e workflow ("Trio e2e (simulator)", "Loop e2e (TandemKit)", "Trio e2e (DASH)", …) with `./trio-test-ci`, follow it, download its run (report.html, screenshots, agent summary) and offer the PR comment. Use when the user asks to test a Trio, TandemKit or other submodule PR "in CI", "on GitHub Actions", "on the workers", "via the workflow", or wants an e2e run without tying up this Mac's simulator or phone. Never from inside a harness job.
---

# trio-test-ci — the e2e test on GitHub Actions

**Never from inside a harness job.** This skill starts a job; a job must not start another one. `trio-test-ci` refuses
when `TH_JOB_AGENT=1` (a job's agent, in CI or the web UI) or `GITHUB_ACTIONS=true`; do not work around that with
`gh workflow run`. This skill lives in `host-skills/`, not `.claude/skills/`, so job agents don't load it.

## Local or CI?

| | CI (this skill) | Local (`trio-test-e2e` skill) |
|---|---|---|
| Where | the self-hosted macOS workers | this Mac's simulator or test iPhone |
| Devices | iOS Simulator, optionally a paired watch simulator | simulator, jailbroken iPhone (rooted-vnc), any iPhone (iphone-usb) |
| Who tests | the workflow's sandboxed agent, from `--instructions` | you, interactively |
| Ties up this Mac | no | yes (builds take 30–60 min) |

Pick CI when the user asks for it, or for a simulator run they don't need to watch. Pick local for a real iPhone, or
when they want to steer the testing.

## 1. Trigger

```
cd ~/repos/trio-test-harness
./trio-test-ci <Trio PR|owner/repo#N|branch> [-s <submodule PR|NAME@branch>]... [options] --no-follow
```

| Request | Flag |
|---|---|
| the paired Apple Watch too | `--devices phone+watch` (`auto` lets a small model decide); `--watch-model 40mm` … `49mm` |
| Pump Simulator + simulated CGM | default (`--no-smoke` stops at the home screen) |
| Tandem against faketandem | `--pump faketandem [--pump-setup walk] [--pump-scenario recent-doses]`: the "… e2e (TandemKit)" workflow, on Trio `feat/tandem` or LoopWorkspace `feat/tandem-next-dev` unless a branch is given (trio-fake-devices skill) |
| Omnipod against the pod emulator | `--pump pod-dash` or `--pump pod-o5` `[--pump-setup walk] [--pod-ref REF]`: the "… e2e (DASH)" / "… e2e (O5)" workflow (Trio dev; `--app loop` runs LoopWorkspace `next-dev` unless a branch is given; trio-fake-devices skill) |
| an emulated FreeStyle Libre 3 as the CGM | `--cgm libre3` (Trio, with the Pump Simulator or faketandem; trio-fake-devices skill) |
| an emulated Dexcom G7 as the CGM | `--cgm g7` (the same) |
| uploads to Nightscout | `--nightscout`: a real Nightscout beside the simulator, Trio connected and uploading (Trio only; trio-fake-devices skill) |
| several pump scenarios | `--pump-scenario pump-reset,clock-fall-back` (one agent pass each; `--agent-minutes` is per scenario), or `auto` |
| Loop instead of Trio | `--app loop` |
| walk onboarding | `--walk-onboarding` |
| what to test | `--instructions "…"`: numbered flows with the expected result of each, what to screenshot, and which phone log lines prove it (`logs trio --grep …`). The agent sees only this and the PR. |
| enough time | `--agent-minutes N` (default 30; add the waits a flow needs, e.g. a 2 min timeout ×2) |
| model | `--model claude-opus-5-6` (default `claude-sonnet-5-6`; `--help` lists the known IDs) |
| thinking level | `--effort medium`, `high` or `xhigh` (default: Claude Code\'s own) |
| run a harness branch's workflow | `--ref <branch>` (to try a harness change before merging it) |

Leave `--comment` off unless the user already said to post (see step 4). There is a workflow per app and pump
(`trio-e2e-simulator.yml`, `trio-e2e-tandemkit.yml`, `trio-e2e-dash.yml`, `trio-e2e-o5.yml` and the same four for
`loop-`; all call the job in `.github/workflows/e2e.yml`). `--app` and `--pump` pick it, and the other flags map
1:1 to that workflow's inputs: a flag of another pump (`--pump-scenario` without `--pump faketandem`, `--pod-ref`
without a pod) is refused before anything is triggered. `./trio-test-ci --help` lists them. `--combined` starts
"Combined e2e" instead (e2e.yml itself, the app and the pump as inputs): use it with `--ref <branch>` for a harness
branch that adds or renames a workflow file, since GitHub starts only workflows whose file is on `main` already.

## 2. Follow

The run takes 30–90 minutes. Do not poll. Run `./trio-test-ci --attach <run id> --compact` (or
`gh run watch <id> -R jwoglom/trio-test-harness --exit-status`) in the background and continue when it ends.
`gh run view <id> -R jwoglom/trio-test-harness --json jobs` lists each step's conclusion.

## 3. Read the result

```
mkdir -p <scratch>/ci-<id> && cd <scratch>/ci-<id>
gh run download <id> -R jwoglom/trio-test-harness -n trio-e2e-<id>     # agent-summary.md, report.html, screenshots/, steps.jsonl, pr.md
                                                                       # (a Loop run's artifact is loop-e2e-<id>)
gh run view <id> -R jwoglom/trio-test-harness --log > job.log          # the agent's tool calls, if something went wrong
```
Read `agent-summary.md`, then look at the screenshots yourself before believing it. A job can succeed while the agent
finished `partial` or `failed`: the verdict is in the summary, not the job's colour. If the agent was blocked by the
harness (not by the PR), say so and fix or report the harness, not the PR. Publish `report.html` as an Artifact.

## 4. PR comment

Ask the user first (AskUserQuestion). Then post that run's comment without re-testing:
`gh workflow run e2e-comment.yml -R jwoglom/trio-test-harness -f pr=<PR link or owner/repo#N> -f run_id=<id>` (add
`-f app=loop` for a Loop run) posts the comment generated from the run, the same one `--comment` would have posted. To
post one you wrote instead, add `-F body=@comment.md` (`@` makes gh fail on a missing file; `-f body="$(cat
comment.md)"` sends it empty).

## 5. Summarize

Verdict, the commit tested, the run link, what was exercised, what was not and why, the artifact link.
