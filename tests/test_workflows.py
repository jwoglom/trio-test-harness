"""The e2e workflows: the eight that people start (written by ci/workflows.py), the shared job they call (e2e.yml),
the comment workflow, and ./trio-test-ci, which picks one of the eight. Read as text: the files have one layout."""
import importlib.machinery
import importlib.util
import re
import sys
import unittest
from argparse import Namespace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
sys.path.insert(0, str(REPO_ROOT / "ci"))
import workflows as W  # noqa: E402  (ci/workflows.py)

NAMES = {("trio", "simulator"): "Trio e2e (simulator)", ("trio", "faketandem"): "Trio e2e (TandemKit)",
         ("trio", "pod-dash"): "Trio e2e (DASH)", ("trio", "pod-o5"): "Trio e2e (O5)",
         ("loop", "simulator"): "Loop e2e (simulator)", ("loop", "faketandem"): "Loop e2e (TandemKit)",
         ("loop", "pod-dash"): "Loop e2e (DASH)", ("loop", "pod-o5"): "Loop e2e (O5)"}
COMMON = ["submodules", "cherry_pick", "submodule_cherry_pick", "skip_onboarding", "smoke", "devices", "watch_model",
          "claude_model", "agent_instructions", "agent_minutes", "post_comment", "sim_device", "sim_runtime", "xcode"]
PUMP_INPUTS = {"simulator": {"configuration"}, "faketandem": {"pump_setup", "pump_scenario", "pump_scenarios", "faketandem_ref"},
               "pod-dash": {"configuration", "pump_setup", "pod_ref"}, "pod-o5": {"configuration", "pump_setup", "pod_ref"}}


def inputs_of(text: str) -> dict[str, dict]:
    """A workflow's inputs: name -> {type, default?, options?}, from the block under `    inputs:`."""
    block = text.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
    out: dict[str, dict] = {}
    name = None
    for line in block.splitlines():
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


SHARED = inputs_of((WORKFLOWS / "e2e.yml").read_text())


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
            self.assertEqual(set(got), {app, *COMMON, *PUMP_INPUTS[pump]}, (app, pump))
            self.assertLessEqual(len(got), W.MAX_INPUTS)

    def test_tandemkit_offers_every_scenario_in_order(self):
        from harness.faketandem import SCENARIOS
        for app in W.APPS:
            options = inputs_of(text_of(app, "faketandem"))["pump_scenario"]["options"]
            self.assertEqual([o.strip('"') for o in options.strip("[]").split(", ")], ["none", "auto", *SCENARIOS])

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


class SharedJob(unittest.TestCase):
    def test_it_is_only_ever_called(self):
        text = (WORKFLOWS / "e2e.yml").read_text()
        self.assertIn("  workflow_call:\n", text)
        self.assertNotIn("workflow_dispatch", text)
        self.assertNotIn("comment_on_run", text)

    def test_every_caller_passes_inputs_the_job_has_in_the_type_it_declares(self):
        for (app, pump) in NAMES:
            text = text_of(app, pump)
            offered, passed = inputs_of(text), with_of(text)
            self.assertIn("    uses: ./.github/workflows/e2e.yml\n    secrets: inherit\n", text)
            self.assertEqual((passed["app"], passed["pump"]), (app, pump))
            self.assertEqual(set(passed) - set(SHARED), set(), (app, pump))
            # everything offered is passed on, the app's own PR or branch as `trio`
            self.assertEqual(set(passed), {"app", "pump", "trio", *(set(offered) - {app})}, (app, pump))
            for name, spec in offered.items():
                target = "trio" if name == app else name
                want = SHARED[target]["type"]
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

    def test_the_pod_ref_reaches_the_pod(self):
        text = (WORKFLOWS / "e2e.yml").read_text()
        self.assertIn("IN_POD_REF: ${{ inputs.pod_ref }}", text)
        self.assertIn('args+=(--pod-ref "$IN_POD_REF")', text)
        self.assertIn('args+=(--faketandem-ref "$IN_FAKETANDEM_REF")', text)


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
                walk_onboarding=False, no_smoke=False, pump=None, pump_setup=None, pump_scenario=None,
                faketandem_ref=None, pod_ref=None, devices=None, watch_model=None, model=None, instructions=None,
                agent_minutes=None, comment=False, sim_device=None, sim_runtime=None, xcode=None)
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
                          walk_onboarding=True, no_smoke=True, devices="auto", watch_model="41mm", model="opus",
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

    def test_an_option_of_another_pump_is_refused_here(self):
        for kw in (dict(pump_setup="walk"), dict(pump_scenario="recent-doses"), dict(faketandem_ref="x"), dict(pod_ref="x"),
                   dict(pump="faketandem", pod_ref="x"), dict(pump="pod-dash", pump_scenario="recent-doses"),
                   dict(pump="pod-o5", faketandem_ref="x"), dict(pump="faketandem", configuration="Release")):
            with self.assertRaises(SystemExit, msg=kw):
                self.ci.workflow_fields(args(**kw))


if __name__ == "__main__":
    unittest.main()
