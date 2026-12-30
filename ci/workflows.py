"""Writes the e2e workflows of one app and pump: eight thin callers of the job in e2e.yml.

    python3 ci/workflows.py            # write .github/workflows/{trio,loop}-e2e-{simulator,tandemkit,dash,o5}.yml
    python3 ci/workflows.py --check    # exit 1 if a file is missing or differs from what this would write

                 simulator                TandemKit                DASH                O5
    Trio         trio-e2e-simulator.yml   trio-e2e-tandemkit.yml   trio-e2e-dash.yml   trio-e2e-o5.yml
    Loop         loop-e2e-simulator.yml   loop-e2e-tandemkit.yml   loop-e2e-dash.yml   loop-e2e-o5.yml

The app and the pump are fixed by the workflow, so each offers only the inputs its pump has: the pump's setup and
history for TandemKit (faketandem), the pump's setup and pod's ref for a pod, neither for the Pump Simulator. Everything
else about a run is the same eight times over, which is why the files are written from here and not by hand:
`tests/test_workflows.py` fails when one was edited, or this was and they were not written again. ./trio-test-ci picks
the file from --app and --pump (`workflow_file` here is its table too).

e2e.yml is not written here. It holds the job, and is itself "Combined e2e": started by hand it takes the app and the
pump as inputs beside all the others, as it did before there were eight.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from harness.buildoptions import OPTIONS, WATCH_SIZES, XCODES  # noqa: E402
from harness.models import DEFAULT_MODEL, EFFORTS, MODELS  # noqa: E402

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
MAX_INPUTS = 25         # workflow_dispatch takes no more

# key -> the app's name, the input that takes its own PR or branch, its repo and what a blank input checks out
APPS = {
    "trio": {"name": "Trio", "ref": "trio", "repo": "nightscout/Trio", "base": "dev"},
    "loop": {"name": "Loop", "ref": "loop", "repo": "LoopKit/LoopWorkspace", "base": "feat/tandem-closed-beta"},
}
# --pump value -> the workflow's name in brackets, its file's suffix, and what it is
PUMPS = {
    "simulator": {"title": "simulator", "slug": "simulator", "what": "the app's Pump Simulator and simulated CGM"},
    "faketandem": {"title": "TandemKit", "slug": "tandemkit",
                   "what": "TandemKit against faketandem, an emulated Tandem Mobi (harness/faketandem.py)"},
    "pod-dash": {"title": "DASH", "slug": "dash",
                 "what": "OmnipodKit against pod, an emulated Omnipod DASH pod (harness/pod.py)"},
    "pod-o5": {"title": "O5", "slug": "o5", "what": "OmnipodKit against pod, an emulated Omnipod 5 pod (harness/pod.py)"},
}
# What a blank PR-or-branch input means where the app's base branch is not the one for the pump, with why. The form
# shows it as the input's default, and a cleared field still means it.
#   TandemKit: the app's branch that carries the TandemKit submodule (Trio dev has none).
#   A pod on Loop: Loop's base branch pins an OmnipodKit that mocks the pod in the Simulator, and next-dev one that
#   talks to it (pod.check_source refuses the first).
REF_DEFAULTS = {
    ("trio", "faketandem"): ("feat/tandem", "the Trio branch with TandemKit"),
    ("loop", "faketandem"): ("feat/tandem-next-dev", "the LoopWorkspace branch with TandemKit on next-dev"),
    ("loop", "pod-dash"): ("next-dev", "which pins an OmnipodKit that talks to the pod; feat/tandem-closed-beta, the "
                                       "harness's own default for Loop, does not"),
    ("loop", "pod-o5"): ("next-dev", "which pins an OmnipodKit that talks to the pod; feat/tandem-closed-beta, the "
                                     "harness's own default for Loop, does not"),
}


def ref_default(app: str, pump: str) -> str | None:
    return REF_DEFAULTS.get((app, pump), (None, ""))[0]


def workflow_file(app: str, pump: str) -> str:
    return f"{app}-e2e-{PUMPS[pump]['slug']}.yml"


def workflow_name(app: str, pump: str) -> str:
    return f"{APPS[app]['name']} e2e ({PUMPS[pump]['title']})"


def scenarios() -> list[str]:
    from harness.faketandem import SCENARIOS
    return list(SCENARIOS)


def inputs(app: str, pump: str) -> list[tuple[str, dict]]:
    """The workflow's inputs, in the order its form shows them."""
    a = APPS[app]
    pod, tandem = pump.startswith("pod-"), pump == "faketandem"
    cgm = "CGM Simulator" if app == "loop" else "Glucose Simulator"
    default = ref_default(app, pump)
    if default:
        blank = f"blank: {default}, {REF_DEFAULTS[(app, pump)][1]}"
    else:
        blank = f"blank: {a['base']}, or the branch that has the submodule"
    out: list[tuple[str, dict]] = [
        (a["ref"], {"description": f"PR or branch of {a['repo']} (PR link, owner/repo#N, a PR number, or a branch; {blank})",
                    "type": "string", **({"default": default} if default else {})}),
        ("submodules", {"description": "Submodules (PR links or branches: PR link, owner/repo#N, or NAME@branch; "
                                       "space-separated)", "type": "string"}),
        ("cherry_pick", {"description": f"Cherry-pick onto {a['repo']}, in order (its PR = its own commits, commit sha, "
                                        "A..B, or branch; space-separated)", "type": "string"}),
        ("submodule_cherry_pick", {"description": "Cherry-pick onto submodules, in order (submodule PR, NAME@sha, "
                                                  "NAME@A..B, NAME@branch; space-separated)", "type": "string"}),
    ]
    if not tandem:      # TandemKit's virtual pump exists in Debug builds only
        out.append(("configuration", {"description": "Build configuration", "type": "choice",
                                      "options": ["Debug", "Release"], "default": "Debug"}))
    out.append(("skip_onboarding", {"description": "Skip onboarding", "type": "boolean", "default": True}))
    if tandem:
        smoke = f"After launch, add the {cgm} (the Tandem pump follows pump_setup). Off: stop at the home screen"
    elif pod:
        smoke = (f"After launch, add the {cgm} and, with pump_setup preseed, pair the pod. Off: stop at the home screen, "
                 "the pod unpaired")
    else:
        smoke = f"After launch, add the {cgm} and the Pump Simulator. Off: stop at the home screen"
    out.append(("smoke", {"description": smoke, "type": "boolean", "default": True}))
    if app == "trio" and not pod:       # one ImpossiBLE provider per app, and the sensors are driven in Trio only
        out.append(("cgm", {"description": "CGM: simulator (the Glucose Simulator), libre3 (an emulated FreeStyle Libre 3; "
                                           "needs a LibreLoop with libre3sim support: Trio dev) or g7 (an emulated Dexcom "
                                           "G7). The smoke stage pairs either through the app's screens",
                            "type": "choice", "options": ["simulator", "libre3", "g7"], "default": "simulator"}))
    if tandem:
        out += [
            ("pump_setup", {"description": "preseed (the app starts with the pump already paired) or walk (the agent "
                                           "pairs it in the app)",
                            "type": "choice", "options": ["preseed", "walk"], "default": "preseed"}),
            ("pump_scenario", {"description": "What the pump did in the hours before the app connects (none: no history; "
                                              "auto: a small model picks up to 4 from the PRs, run one after another). "
                                              "Each preset is described in the README's faketandem section",
                               "type": "choice", "options": ["none", "auto", *scenarios()], "default": "none"}),
            ("pump_scenarios", {"description": "Several presets, comma-separated, tested one after another in this job, "
                                               "each from a new pump and a reinstalled app, with an agent pass each "
                                               "(overrides pump_scenario; at most 6)", "type": "string"}),
            ("faketandem_ref", {"description": "faketandem branch, tag or commit to build (blank: main)", "type": "string"}),
        ]
    if pod:
        out += [
            ("pump_setup", {"description": "preseed (the smoke stage pairs, primes and starts the pod through the app's "
                                           "own setup) or walk (the agent pairs it in the app)",
                            "type": "choice", "options": ["preseed", "walk"], "default": "preseed"}),
            ("pod_ref", {"description": "LoopKit/pod branch or tag to build (blank: main)", "type": "string"}),
        ]
    if app == "trio":       # the harness has no flow for Loop's Nightscout service
        out.append(("nightscout", {"description": "Run a real Nightscout beside the simulator and connect Trio to it, "
                                                  "uploads on", "type": "boolean", "default": False}))
    out += [
        ("devices", {"description": "Devices: phone (the iPhone app only), phone+watch (also the app's Watch app on a "
                                    "paired watch simulator), or auto (a small model decides from the app's and "
                                    "submodules' PRs)",
                     "type": "choice", "options": ["phone", "phone+watch", "auto"], "default": "phone"}),
        ("watch_model", {"description": "Watch size when the watch is used (default: TH_WATCH_SIM_DEVICE, Apple Watch "
                                        "Series 11 (46mm))",
                         "type": "choice", "options": ["default", *WATCH_SIZES],
                         "default": "default"}),
        ("claude_model", {"description": f"Claude model ID for the agent. Known: {', '.join(MODELS)}",
                          "type": "string", "default": DEFAULT_MODEL}),
        ("claude_effort", {"description": "Thinking level (effort) for the agent (default: Claude Code's own for the "
                                          "model)",
                           "type": "choice", "options": ["default", *EFFORTS], "default": "default"}),
        ("agent_instructions", {"description": "Extra focus for the agent", "type": "string"}),
        ("agent_minutes", {"description": "Agent time limit (minutes)" + (", per pump scenario" if tandem else ""),
                           "type": "number", "default": 30}),
        ("post_comment", {"description": "Post PR comment", "type": "boolean", "default": False}),
        ("sim_device", {"description": "Simulator device", "type": "string", "default": "iPhone 17"}),
        ("sim_runtime", {"description": "Simulator runtime, e.g. iOS 26.3 (blank: newest installed)", "type": "string"}),
        ("xcode", {"description": "Xcode", "type": "choice", "options": list(XCODES), "default": OPTIONS["xcode"][2]}),
    ]
    return out


def _scalar(v) -> str:
    """A YAML scalar: true/false, a number, or a double-quoted string (JSON's quoting is YAML's)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(v, ensure_ascii=False)


def render(app: str, pump: str) -> str:
    a, p = APPS[app], PUMPS[pump]
    emulated = pump != "simulator"
    fields = inputs(app, pump)
    ref = a["ref"]
    setup = "${{ format(' ({0})', inputs.pump_setup) }}" if emulated else ""
    if (fallback := ref_default(app, pump)):
        # the branch is always part of the run: a cleared field means the workflow's default
        source = f"${{{{ inputs.{ref} || '{fallback}' }}}}${{{{ inputs.submodules && ' + ' || '' }}}}"
    else:
        # a blank field with a submodule PR leaves the branch to the harness (the one that pins that submodule)
        source = (f"${{{{ inputs.{ref} || (!inputs.submodules && '{a['base']}') || '' }}}}"
                  f"${{{{ inputs.{ref} && inputs.submodules && ' + ' || '' }}}}")
    lines = [
        "# Written by ci/workflows.py: edit that and run it, not this file (tests/test_workflows.py checks).",
        f"# {a['name']} on the iOS Simulator with {p['what']}:",
        "# the e2e job (e2e.yml, which is also Combined e2e), with the app and the pump fixed and this pump's inputs.",
        f"#   gh workflow run {workflow_file(app, pump)} -R jwoglom/trio-test-harness -f {ref}=<PR or branch> -f post_comment=true",
        f"#   ./trio-test-ci <PR or branch>{'' if app == 'trio' else ' --app loop'}{' --pump ' + pump if emulated else ''}",
        f"name: {workflow_name(app, pump)}",
        # what is under test: the app's PR or branch (or what a blank one checks out), then the submodules
        f"run-name: \"{a['name']} {p['title']}: {source}${{{{ inputs.submodules }}}}{setup}\"",
        "",
        "on:",
        "  workflow_dispatch:",
        "    inputs:",
    ]
    for name, spec in fields:
        lines.append(f"      {name}:")
        lines.append(f"        description: {_scalar(spec['description'])}")
        lines.append(f"        type: {spec['type']}")
        if "options" in spec:
            lines.append("        options: [" + ", ".join(_scalar(o) for o in spec["options"]) + "]")
        if "default" in spec:
            lines.append(f"        default: {_scalar(spec['default'])}")
    lines += [
        "",
        "permissions:",
        "  contents: read",
        "",
        "# No concurrency group here: e2e.yml has it, from the inputs passed below, so the same test queues behind itself",
        "# whether it was started here or as Combined e2e, and a caller never waits on a group its own job holds.",
        "jobs:",
        "  e2e:",
        "    uses: ./.github/workflows/e2e.yml",
        "    secrets: inherit",
        "    with:",
        f"      app: {app}",
        f"      pump: {pump}",
    ]
    for name, spec in fields:
        if name == ref:
            # the shared job's name for the app's own PR or branch; a cleared field means the workflow's default
            fallback = ref_default(app, pump)
            lines.append(f"      trio: ${{{{ inputs.{name}{f" || '{fallback}'" if fallback else ''} }}}}")
        elif name in OPTIONS:
            continue
        elif spec["type"] == "number":
            # the shared job takes agent_minutes as a string: a called workflow takes only the type it declares
            lines.append(f"      {name}: ${{{{ format('{{0}}', inputs.{name}) }}}}")
        else:
            lines.append(f"      {name}: ${{{{ inputs.{name} }}}}")
    # one input in the shared job (harness/buildoptions.py): Combined e2e's form has no room for each (MAX_INPUTS)
    packed = ", ".join(f'"{name}": ${{{{ toJSON(inputs.{name}) }}}}' for name, _ in fields if name in OPTIONS)
    lines.append(f"      build_options: '{{{packed} }}'")
    return "\n".join(lines) + "\n"


def all_workflows() -> dict[str, str]:
    return {workflow_file(app, pump): render(app, pump) for app in APPS for pump in PUMPS}


def stale() -> list[str]:
    """The files that are missing or differ from what `render` writes."""
    return [name for name, text in all_workflows().items()
            if not (WORKFLOWS / name).is_file() or (WORKFLOWS / name).read_text() != text]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--check"]:
        out = stale()
        for name in out:
            print(f"{WORKFLOWS / name} is not what ci/workflows.py writes; run: python3 ci/workflows.py")
        return 1 if out else 0
    if argv:
        print(__doc__)
        return 2
    for name, text in all_workflows().items():
        (WORKFLOWS / name).write_text(text)
        print(WORKFLOWS / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
