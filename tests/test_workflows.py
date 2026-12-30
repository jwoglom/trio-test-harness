"""The e2e workflows: the eight of one app and pump (written by ci/workflows.py), the job they call (e2e.yml, which
started by hand is "Combined e2e"), the comment workflow, and ./trio-test-ci, which picks among them. Read as text:
the files have one layout."""
import importlib.machinery
import importlib.util
import json
import re
import sys
import unittest
from argparse import Namespace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
sys.path.insert(0, str(REPO_ROOT / "ci"))
import workflows as W  # noqa: E402  (ci/workflows.py)

sys.path.insert(0, str(REPO_ROOT))
from harness.buildoptions import OPTIONS  # noqa: E402

NAMES = {("trio", "simulator"): "Trio e2e (simulator)", ("trio", "faketandem"): "Trio e2e (TandemKit)",
         ("trio", "pod-dash"): "Trio e2e (DASH)", ("trio", "pod-o5"): "Trio e2e (O5)",
         ("loop", "simulator"): "Loop e2e (simulator)", ("loop", "faketandem"): "Loop e2e (TandemKit)",
         ("loop", "pod-dash"): "Loop e2e (DASH)", ("loop", "pod-o5"): "Loop e2e (O5)"}
COMMON = ["submodules", "cherry_pick", "submodule_cherry_pick", "skip_onboarding", "smoke", "devices", "watch_model",
          "claude_model", "claude_effort", "agent_instructions", "agent_minutes", "post_comment", "sim_device", "sim_runtime",
          "xcode"]
PUMP_INPUTS = {"simulator": {"configuration"}, "faketandem": {"pump_setup", "pump_scenario", "pump_scenarios", "faketandem_ref"},
               "pod-dash": {"configuration", "pump_setup", "pod_ref"}, "pod-o5": {"configuration", "pump_setup", "pod_ref"}}
APP_INPUTS = {"trio": {"nightscout"}, "loop": set()}        # the harness connects only Trio to Nightscout
RENAMED = {name: "build_options" for name in OPTIONS}     # a caller's name -> the shared job's


def inputs_of(text: str, trigger: str = "workflow_dispatch") -> dict[str, dict]:
    """A trigger's inputs: name -> {type, default?, options?}, from the block under its `    inputs:`."""
    block = text.split(f"  {trigger}:\n    inputs:\n", 1)[1]
    out: dict[str, dict] = {}
    name = None
    for line in block.splitlines():
        if re.match(r"\S|  \S", line):      # the next trigger, or the end of `on:`
            break
        if (m := re.fullmatch(r"      (\w+):", line)):
            name = m.group(1)
            out[name] = {}
        elif name and (m := re.fullmatch(r"        (type|default|options): (.*)", line)):
            out[name][m.group(1)] = m.group(2).strip()
    return out


def with_of(text: str) -> dict[str, str]:
    block = text.split("    with:\n", 1)[1]
    return dict(re.findall(r"^      (\w+): (.*)$", block, re.M))


def text_of(app: str, pump: str) -> str:
    return (WORKFLOWS / W.workflow_file(app, pump)).read_text()


def trio_test_ci():
    loader = importlib.machinery.SourceFileLoader("trio_test_ci", str(REPO_ROOT / "trio-test-ci"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("trio_test_ci", loader))
    loader.exec_module(module)
    return module


JOB = (WORKFLOWS / "e2e.yml").read_text()
SHARED = inputs_of(JOB, "workflow_call")          # what a calling workflow passes
COMBINED = inputs_of(JOB, "workflow_dispatch")    # what "Combined e2e" offers when started by hand


def options(spec: dict) -> list[str]:
    return [o.strip().strip('"') for o in spec["options"].strip("[]").split(",")]


class Written(unittest.TestCase):
    def test_the_files_are_what_the_script_writes(self):
        self.assertEqual(W.stale(), [], "run: python3 ci/workflows.py")

    def test_there_is_one_per_app_and_pump_under_its_name(self):
        self.assertEqual(set(NAMES), {(a, p) for a in W.APPS for p in W.PUMPS})
        for (app, pump), name in NAMES.items():
            self.assertIn(f"\nname: {name}\n", text_of(app, pump), (app, pump))
        self.assertEqual(len({W.workflow_file(a, p) for a, p in NAMES}), 8)

    def test_the_pumps_are_the_pipelines(self):
        from harness import pipeline
        self.assertEqual(list(W.PUMPS), pipeline.PUMPS)


class Inputs(unittest.TestCase):
    def test_each_offers_only_what_its_pump_has(self):
        for (app, pump) in NAMES:
            got = inputs_of(text_of(app, pump))
            self.assertEqual(list(got)[0], app, "the app's own PR or branch comes first, under the app's name")
            # the simulated Libre 3: Trio's driver only, and not beside a pod (harness/libre3.py)
            cgm = {"cgm"} if app == "trio" and not pump.startswith("pod-") else set()
            self.assertEqual(set(got), {app, *COMMON, *PUMP_INPUTS[pump], *APP_INPUTS[app], *cgm}, (app, pump))
            self.assertLessEqual(len(got), W.MAX_INPUTS)

    def test_tandemkit_offers_every_scenario_in_order(self):
        from harness.faketandem import SCENARIOS
        for app in W.APPS:
            self.assertEqual(options(inputs_of(text_of(app, "faketandem"))["pump_scenario"]), ["none", "auto", *SCENARIOS])

    def test_a_blank_branch_is_the_one_for_the_pump(self):
        # TandemKit: the app's branch that has it. A pod on Loop: the branch whose OmnipodKit talks to one.
        want = {("trio", "faketandem"): "feat/tandem", ("loop", "faketandem"): "feat/tandem-next-dev",
                ("loop", "pod-dash"): "next-dev", ("loop", "pod-o5"): "next-dev"}
        for (app, pump) in NAMES:
            text = text_of(app, pump)
            branch = want.get((app, pump))
            if branch:
                self.assertEqual(inputs_of(text)[app]["default"], f'"{branch}"', (app, pump))
                # a cleared field still means it, and the run's name says so
                self.assertEqual(with_of(text)["trio"], f"${{{{ inputs.{app} || '{branch}' }}}}", (app, pump))
                self.assertIn(f"${{{{ inputs.{app} || '{branch}' }}}}", text.split("run-name:", 1)[1].split("\n", 1)[0])
            else:
                self.assertNotIn("default", inputs_of(text)[app], (app, pump))
                self.assertEqual(with_of(text)["trio"], f"${{{{ inputs.{app} }}}}", (app, pump))


class Combined(unittest.TestCase):
    """e2e.yml started by hand: every app and pump, with all the parameters, as before there were eight."""

    def test_it_is_combined_e2e_and_the_job_the_others_call(self):
        self.assertIn("\nname: Combined e2e\n", JOB)
        self.assertIn("  workflow_dispatch:\n    inputs:\n", JOB)
        self.assertIn("  workflow_call:\n    inputs:\n", JOB)

    def test_it_has_every_parameter_but_the_comment_mode(self):
        want = ["app", "trio", "submodules", "cherry_pick", "submodule_cherry_pick", "configuration", "skip_onboarding",
                "smoke", "cgm", "pump", "pump_setup", "pump_scenario", "pump_scenarios", "nightscout", "devices",
                "claude_model", "claude_effort", "agent_instructions", "agent_minutes", "post_comment", "build_options"]
        self.assertEqual(list(COMBINED), want)
        # the rest are keys of build_options, and its description names each
        text = JOB.split("  workflow_call:", 1)[0].split("      build_options:\n", 1)[1].split("\n", 1)[0]
        for name in OPTIONS:
            self.assertIn(name, text)
            self.assertNotIn(f"inputs.{name}", JOB)
        self.assertEqual(COMBINED["build_options"]["default"], '"{}"')
        self.assertLessEqual(len(COMBINED), W.MAX_INPUTS)
        for gone in ("comment_on_run", "comment_body"):
            self.assertNotIn(f"      {gone}:", JOB)
            self.assertNotIn(f"inputs.{gone}", JOB)

    def test_the_models_and_thinking_levels_are_the_harnesss(self):
        from harness.models import DEFAULT_MODEL, EFFORTS, MODELS
        self.assertEqual(COMBINED["claude_model"]["type"], "string")     # free text; the list is for reference
        self.assertIn(", ".join(MODELS), JOB)
        self.assertEqual(COMBINED["claude_model"]["default"].strip('"'), DEFAULT_MODEL)
        self.assertEqual(tuple(options(COMBINED["claude_effort"])), ("default", *EFFORTS))
        page = (W.REPO_ROOT / "harness" / "webui.html").read_text()
        suggested = page.split('<datalist id="models">')[1].split("</datalist>")[0]
        self.assertEqual(tuple(re.findall(r'value="([^"]+)"', suggested)), MODELS)
        self.assertNotIn("|| 'sonnet'", JOB)

    def test_its_choices_are_the_harnesss(self):
        from harness import pipeline
        from harness.faketandem import SCENARIOS
        self.assertEqual(options(COMBINED["pump"]), pipeline.PUMPS)
        self.assertEqual(options(COMBINED["pump_scenario"]), ["none", "auto", *SCENARIOS])
        self.assertEqual(options(COMBINED["app"]), list(W.APPS))

    def test_both_ways_in_declare_the_same_inputs(self):
        # the job reads `inputs` and cannot tell a run started here from one that was called
        self.assertEqual(set(COMBINED), set(SHARED))
        for name, spec in COMBINED.items():
            called = SHARED[name]
            self.assertEqual(called["type"], "boolean" if spec["type"] == "boolean" else "string", name)
            if "default" in spec:
                self.assertEqual(spec["default"].strip('"'), called["default"].strip('"'), name)
            else:
                self.assertEqual(called["default"], '""', name)

    def test_one_concurrency_group_for_both(self):
        self.assertIn("\nconcurrency:\n  group: e2e-${{ inputs.app }}-${{ inputs.trio }}-${{ inputs.submodules }}-"
                      "${{ inputs.pump }}-${{ inputs.pump_setup }}-${{ inputs.cgm }}\n  cancel-in-progress: false\n", JOB)
        for (app, pump) in NAMES:
            self.assertNotIn("\nconcurrency:", text_of(app, pump), (app, pump))


class SharedJob(unittest.TestCase):
    def test_every_caller_passes_inputs_the_job_has_in_the_type_it_declares(self):
        for (app, pump) in NAMES:
            text = text_of(app, pump)
            offered, passed = inputs_of(text), with_of(text)
            self.assertIn("    uses: ./.github/workflows/e2e.yml\n    secrets: inherit\n", text)
            self.assertEqual((passed["app"], passed["pump"]), (app, pump))
            self.assertEqual(set(passed) - set(SHARED), set(), (app, pump))
            # everything offered is passed on, the app's own PR or branch as `trio`
            self.assertEqual(set(passed), {"app", "pump", "trio", *(RENAMED.get(n, n) for n in set(offered) - {app})}, (app, pump))
            for name, spec in offered.items():
                target = "trio" if name == app else RENAMED.get(name, name)
                want = SHARED[target]["type"]
                if target == "build_options":
                    self.assertIn(f'"{name}": ${{{{ toJSON(inputs.{name}) }}}}', passed[target], (app, pump))
                    continue
                if spec["type"] == "boolean":
                    self.assertEqual((want, passed[target]), ("boolean", f"${{{{ inputs.{name} }}}}"), name)
                elif spec["type"] == "number":
                    # a number reaches the job as a string, through format()
                    self.assertEqual((want, passed[target]), ("string", f"${{{{ format('{{0}}', inputs.{name}) }}}}"), name)
                else:
                    self.assertEqual(want, "string", name)

    def test_what_a_caller_leaves_out_has_a_default(self):
        for name, spec in SHARED.items():
            self.assertIn("default", spec, name)
        self.assertEqual((SHARED["pump"]["default"], SHARED["pump_setup"]["default"], SHARED["configuration"]["default"]),
                         ("simulator", "preseed", "Debug"))

    def test_the_cgm_reaches_the_run(self):
        from harness import pipeline
        self.assertIn("IN_CGM: ${{ inputs.cgm || 'simulator' }}", JOB)
        self.assertIn('args+=(--cgm "$IN_CGM")', JOB)
        self.assertIn('"$IN_CGM" stop --save --run', JOB)
        for cgm in pipeline.CGMS[1:]:
            self.assertRegex(JOB, rf"name: Set up Go\n        if: .*inputs\.cgm == '{cgm}'")
            self.assertRegex(JOB, rf"name: Stop the emulated CGM\n        if: .*inputs\.cgm == '{cgm}'")
        for pump in ("simulator", "faketandem"):
            self.assertEqual(options(inputs_of(text_of("trio", pump))["cgm"]), pipeline.CGMS)
        self.assertIn("      cgm: ${{ inputs.cgm }}\n", text_of("trio", "simulator"))

    def test_a_callers_packed_options_are_ones_the_job_takes(self):
        """What GitHub makes of each caller's build_options, with every field at its default and then filled in."""
        from harness import buildoptions as B
        given = {"xcode": "26.2", "sim_device": "iPhone 17 Pro", "sim_runtime": "iOS 26.3", "watch_model": "41mm",
                 "faketandem_ref": "claude/x-1", "pod_ref": "v1.2"}
        for (app, pump) in NAMES:
            text = text_of(app, pump)
            offered = inputs_of(text)
            packed = with_of(text)["build_options"]
            self.assertEqual((packed[0], packed[-1]), ("'", "'"), "a quoted YAML scalar")

            def filled(values):
                return re.sub(r"\$\{\{ toJSON\(inputs\.(\w+)\) \}\}", lambda m: json.dumps(values(m.group(1))), packed[1:-1])
            blank = B.parse(filled(lambda n: offered[n].get("default", "").strip('"')), B.XCODES)
            self.assertEqual(B.job_env(blank), B.job_env({}), (app, pump))
            full = B.parse(filled(given.get), B.XCODES)
            self.assertEqual(full, {n: v for n, v in given.items() if n in offered}, (app, pump))
            B.check_emulators(full, pump, "simulator")

    def test_build_options_reach_the_run(self):
        self.assertIn("IN_BUILD_OPTIONS: ${{ inputs.build_options }}", JOB)
        self.assertIn('args+=(--pod-ref "$IN_POD_REF")', JOB)
        self.assertIn('args+=(--faketandem-ref "$IN_FAKETANDEM_REF")', JOB)
        self.assertIn('args+=(--watch-model "$IN_WATCH_MODEL")', JOB)

    def test_nightscout_reaches_the_harness_and_node_is_set_up_only_for_it(self):
        self.assertIn("IN_NIGHTSCOUT: ${{ inputs.nightscout }}", JOB)
        self.assertIn('if [ "$IN_NIGHTSCOUT" = true ]; then args+=(--nightscout); fi', JOB)
        self.assertIn("        if: inputs.nightscout\n        uses: actions/setup-node@", JOB)
        self.assertIn("        if: always() && inputs.nightscout\n", JOB)
        self.assertEqual((COMBINED["nightscout"]["default"], SHARED["nightscout"]["default"]), ("false", "false"))


class Comment(unittest.TestCase):
    def test_posting_an_earlier_runs_comment_is_its_own_workflow(self):
        text = (WORKFLOWS / "e2e-comment.yml").read_text()
        self.assertEqual(list(inputs_of(text)), ["pr", "run_id", "app", "body"])
        self.assertIn("  workflow_dispatch:\n", text)
        self.assertIn("name: ${{ inputs.app || 'trio' }}-e2e-${{ inputs.run_id }}", text)
        # the artifact it downloads is the one the shared job uploads
        self.assertIn("name: ${{ inputs.app || 'trio' }}-e2e-${{ github.run_id }}", (WORKFLOWS / "e2e.yml").read_text())

    def test_its_pr_is_read_as_a_runs_is(self):
        import inputs as ci_inputs
        self.assertEqual(ci_inputs.plan("jwoglom/TandemKit#609", "")[1], "jwoglom/TandemKit#609")
        self.assertEqual(ci_inputs.plan("https://github.com/nightscout/Trio/pull/1234", "")[1],
                         "https://github.com/nightscout/Trio/pull/1234")
        self.assertEqual(ci_inputs.plan("12", "", app="loop")[1], "LoopKit/LoopWorkspace#12")
        self.assertIsNone(ci_inputs.plan("feat/tandem", "")[1])


def args(**kw) -> Namespace:
    base = dict(trio="", app=None, submodule=[], submodule_cherry_pick=[], cherry_pick=[], configuration=None,
                walk_onboarding=False, no_smoke=False, cgm=None, pump=None, pump_setup=None, pump_scenario=None,
                faketandem_ref=None, pod_ref=None, nightscout=False, devices=None, watch_model=None, model=None, effort=None,
                instructions=None,
                agent_minutes=None, comment=False, sim_device=None, sim_runtime=None, xcode=None, combined=False)
    return Namespace(**{**base, **kw})


class TrioTestCi(unittest.TestCase):
    def setUp(self):
        self.ci = trio_test_ci()

    def test_it_picks_the_workflow_from_the_app_and_the_pump(self):
        for (app, pump) in NAMES:
            self.assertEqual(self.ci.workflow_file(app, pump), W.workflow_file(app, pump))
        self.assertEqual(self.ci.workflow_file(None, None), "trio-e2e-simulator.yml")
        self.assertEqual(self.ci.workflow_file("loop", "pod-o5"), "loop-e2e-o5.yml")

    def test_it_sends_only_inputs_the_workflow_has(self):
        everything = dict(trio="feat/x", submodule=["o/r#1"], cherry_pick=["abc1234"], submodule_cherry_pick=["o/r#2"],
                          walk_onboarding=True, no_smoke=True, devices="auto", watch_model="41mm", model="claude-opus-5-6",
                          effort="xhigh",
                          instructions="look", agent_minutes=20, comment=True, sim_device="iPhone 17",
                          sim_runtime="iOS 26.3", xcode="26.2")
        extra = {"simulator": dict(configuration="Release"),
                 "faketandem": dict(pump_setup="walk", pump_scenario="recent-doses", faketandem_ref="main", configuration="Debug"),
                 "pod-dash": dict(pump_setup="walk", pod_ref="main", configuration="Release"),
                 "pod-o5": dict(pump_setup="walk", pod_ref="main")}
        for (app, pump) in NAMES:
            fields = self.ci.workflow_fields(args(app=app, pump=pump, **everything, **extra[pump]))
            offered = inputs_of(text_of(app, pump))
            self.assertEqual(set(fields) - set(offered), set(), (app, pump))
            self.assertEqual(fields[app], "feat/x")
            self.assertNotIn("app", fields)
            self.assertNotIn("pump", fields)
        self.assertEqual(self.ci.workflow_fields(args(pump="pod-dash", pod_ref="my-branch"))["pod_ref"], "my-branch")
        self.assertEqual(self.ci.workflow_fields(args(pump="faketandem", pump_scenario="a,b")), {"pump_scenarios": "a,b"})
        self.assertEqual(self.ci.workflow_fields(args()), {})
        self.assertEqual(self.ci.workflow_fields(args(nightscout=True)), {"nightscout": "true"})

    def test_combined_sends_the_app_and_the_pump_as_inputs(self):
        self.assertEqual(self.ci.workflow_file("loop", "pod-o5", combined=True), "e2e.yml")
        everything = dict(trio="feat/x", submodule=["o/r#1"], cherry_pick=["abc1234"], submodule_cherry_pick=["o/r#2"],
                          walk_onboarding=True, no_smoke=True, devices="auto", watch_model="41mm", model="claude-opus-5-6",
                          effort="xhigh",
                          instructions="look", agent_minutes=20, comment=True, sim_device="iPhone 17",
                          sim_runtime="iOS 26.3", xcode="26.2", combined=True)
        extra = {"simulator": dict(configuration="Release"),
                 "faketandem": dict(pump_setup="walk", pump_scenario="recent-doses", faketandem_ref="main", configuration="Debug"),
                 "pod-dash": dict(pump_setup="walk", pod_ref="main"), "pod-o5": dict(pump_setup="walk", pod_ref="main")}
        for (app, pump) in NAMES:
            fields = self.ci.workflow_fields(args(app=app, pump=pump, **everything, **extra[pump]))
            self.assertEqual(set(fields) - set(COMBINED), set(), (app, pump))
            self.assertEqual((fields["app"], fields["pump"], fields["trio"]), (app, pump, "feat/x"))
            self.assertNotIn("loop", fields)
        # what was not given is left to the workflow, as before the split
        self.assertEqual(self.ci.workflow_fields(args(combined=True)), {})
        self.assertEqual(self.ci.workflow_fields(args(combined=True, app="loop", submodule=["o/r#1"])),
                         {"app": "loop", "submodules": "o/r#1"})
        self.assertEqual(self.ci.workflow_fields(args(combined=True, pump="pod-o5", pod_ref="x")),
                         {"pump": "pod-o5", "build_options": '{"pod_ref": "x"}'})
        self.assertEqual(self.ci.workflow_fields(args(combined=True, pump="faketandem", faketandem_ref="y", nightscout=True)),
                         {"pump": "faketandem", "build_options": '{"faketandem_ref": "y"}', "nightscout": "true"})
        with self.assertRaises(SystemExit):
            self.ci.workflow_fields(args(combined=True, pod_ref="x"))

    def test_the_emulated_cgms_go_where_they_run(self):
        for kw in ({}, dict(pump="faketandem"), dict(combined=True)):
            for cgm in ("libre3", "g7"):
                self.assertEqual(self.ci.workflow_fields(args(cgm=cgm, **kw))["cgm"], cgm, kw)
        self.assertEqual(self.ci.workflow_fields(args(cgm="simulator", app="loop")), {})
        for kw in (dict(app="loop"), dict(pump="pod-dash"), dict(combined=True, pump="pod-o5")):
            for cgm in ("libre3", "g7"):
                with self.assertRaises(SystemExit, msg=kw):
                    self.ci.workflow_fields(args(cgm=cgm, **kw))

    def test_an_option_of_another_pump_is_refused_here(self):
        for kw in (dict(pump_setup="walk"), dict(pump_scenario="recent-doses"), dict(faketandem_ref="x"), dict(pod_ref="x"),
                   dict(pump="faketandem", pod_ref="x"), dict(pump="pod-dash", pump_scenario="recent-doses"),
                   dict(pump="pod-o5", faketandem_ref="x"), dict(pump="faketandem", configuration="Release"),
                   dict(app="loop", nightscout=True), dict(app="loop", nightscout=True, combined=True)):
            with self.assertRaises(SystemExit, msg=kw):
                self.ci.workflow_fields(args(**kw))


if __name__ == "__main__":
    unittest.main()
