"""`trio-test-harness job run` (harness/jobrun.py): the web UI's job from the command line. Nothing is built, launched
or asked of Claude here: `run_job` and the wait for the device are stand-ins, and the job records live in a temporary
runs/.webui."""
import contextlib
import io
import json
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from harness import cli, jobrun, webui
from harness.util import HarnessError
from tests.test_workflows import WORKFLOWS, inputs_of


class JobsDir(unittest.TestCase):
    """Each test gets its own runs/.webui and output directory."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(webui, "JOBS_DIR", self.tmp / "webui")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.out = self.tmp / "out"

    def make_run_dir(self, name="20261129-120000-example") -> Path:
        rd = self.tmp / "runs" / name
        (rd / "screenshots").mkdir(parents=True)
        (rd / "run.json").write_text(json.dumps({"title": "Example run", "status": "passed",
                                                 "summary": "Invented summary"}))
        (rd / "report.html").write_text("<html>invented report</html>")
        (rd / "steps.jsonl").write_text('{"step": "launch"}\n')
        (rd / "screenshots" / "001.png").write_bytes(b"\x89PNG invented")
        (rd / ".hidden").write_text("left out, as upload-artifact does")
        return rd


class Fields(unittest.TestCase):
    def test_pairs(self):
        self.assertEqual(jobrun.parse_fields(["app=loop", "submodules=example-org/ExampleKit#12",
                                              "agent_instructions=a=b, c"]),
                         {"app": "loop", "submodules": "example-org/ExampleKit#12", "agent_instructions": "a=b, c"})
        self.assertEqual(jobrun.parse_fields(None), {})

    def test_unknown_name_refused_as_github_does(self):
        with self.assertRaisesRegex(HarnessError, "bogus: not an input"):
            jobrun.parse_fields(["bogus=1"])
        with self.assertRaisesRegex(HarnessError, "loop: not an input"):     # the app's workflows' name, not the job's
            jobrun.parse_fields(["loop=next-dev"])

    def test_no_equals_or_twice(self):
        with self.assertRaisesRegex(HarnessError, "NAME=VALUE"):
            jobrun.parse_fields(["trio"])
        with self.assertRaisesRegex(HarnessError, "twice"):
            jobrun.parse_fields(["trio=dev", "trio=main"])

    def test_inputs_are_combined_e2es(self):
        declared = inputs_of((WORKFLOWS / "e2e.yml").read_text())
        self.assertEqual(list(jobrun.INPUTS), list(declared))
        booleans = {name for name, spec in declared.items() if spec["type"] == "boolean"}
        self.assertEqual(set(jobrun.BOOLEANS), booleans)


class Form(unittest.TestCase):
    def test_booleans(self):
        f = jobrun.form({"skip_onboarding": "false", "smoke": "true", "post_comment": "False"})
        self.assertEqual((f["skip_onboarding"], f["smoke"], f["post_comment"]), (False, True, False))
        with self.assertRaisesRegex(HarnessError, "true or false"):
            jobrun.form({"smoke": "maybe"})

    def test_the_workflows_none_values_are_blank(self):
        f = jobrun.form({"pump_scenario": "none", "watch_model": "default", "devices": "phone"})
        self.assertEqual((f["pump_scenario"], f["watch_model"], f["devices"]), ("", "", "phone"))
        self.assertEqual(jobrun.form({"pump_scenario": "recent-doses"})["pump_scenario"], "recent-doses")

    def test_build_options_go_to_the_web_uis_fields(self):
        f = jobrun.form({"pump": "pod-o5", "build_options": '{"pod_ref": "x", "xcode": "26.4", "watch_model": "41mm"}'})
        self.assertEqual((f["pod_ref"], f["xcode"], f["watch_model"]), ("x", "/Applications/Xcode_26.4.app", "41mm"))
        self.assertNotIn("build_options", f)
        self.assertEqual(jobrun.form({"build_options": "{}"}), jobrun.form({}))
        f = webui.Manager.validate(jobrun.form({"cgm": "libre3", "build_options": '{"libre3sim_ref": "abc"}'}))
        self.assertEqual(webui._job_env(f)["TH_LIBRE3SIM_REF"], "abc")
        f = webui.Manager.validate(jobrun.form({"cgm": "g7", "build_options": '{"g7sim_ref": "abc"}'}))
        self.assertEqual((webui._job_env(f)["TH_G7CGM_REF"], "TH_LIBRE3SIM_REF" in webui._job_env(f)), ("abc", False))
        for bad in ('{"xcod": "26.2"}', "[]", '{"pod_ref": "x"}'):
            with self.assertRaisesRegex(HarnessError, "build_options"):
                jobrun.form({"build_options": bad})
        with self.assertRaisesRegex(HarnessError, "on its own"):
            jobrun.form({"xcode": "26.2", "build_options": '{"xcode": "27.0"}'})
        # the names they had before, still taken
        self.assertEqual(jobrun.form(jobrun.parse_fields(["pump=pod-dash", "pod_ref=x"]))["pod_ref"], "x")

    def test_nightscout(self):
        self.assertIs(jobrun.form({"nightscout": "true"})["nightscout"], True)

    def test_xcode_version_is_its_app(self):
        self.assertEqual(jobrun.form({"xcode": "26.2"})["xcode"], "/Applications/Xcode_26.2.app")
        beta = "/Applications/Xcode-beta.app"
        self.assertEqual(jobrun.form({"xcode": beta})["xcode"], beta)

    def test_target(self):
        self.assertEqual(jobrun.form({})["target"], "simulator")
        self.assertEqual(jobrun.form({}, "rooted-vnc")["target"], "rooted-vnc")
        with self.assertRaises(HarnessError):
            jobrun.form({}, "watch")
        self.assertEqual(jobrun.job_target(None), "simulator")
        self.assertEqual(jobrun.job_target("sim"), "simulator")
        self.assertEqual(jobrun.job_target("device"), "rooted-vnc")
        with self.assertRaisesRegex(HarnessError, "simulator or rooted-vnc"):
            jobrun.job_target("iphone-usb")

    def test_th_target_is_not_read(self):
        with mock.patch.dict(os.environ, {"TH_TARGET": "rooted-vnc"}):
            self.assertEqual(jobrun.job_target(None), "simulator")


class Creating(JobsDir):
    def test_a_web_ui_job_record(self):
        job = jobrun._start_job({"submodules": "example-org/ExampleKit#12", "pump": "faketandem",
                                 "pump_scenario": "none", "pump_setup": "walk", "agent_minutes": "15"}, "simulator")
        data = json.loads((job.dir / "job.json").read_text())
        self.assertEqual(job.dir.parent, webui.JOBS_DIR)
        self.assertEqual(data["status"], "queued")
        self.assertEqual(data["server_pid"], os.getpid())
        self.assertEqual(data["pr"], "example-org/ExampleKit#12")
        self.assertEqual(data["e2e_args"], ["--pr", "example-org/ExampleKit#12"])
        inp = data["inputs"]
        self.assertEqual((inp["target"], inp["pump"], inp["pump_setup"], inp["pump_scenario"], inp["agent_minutes"]),
                         ("simulator", "faketandem", "walk", "", 15))
        self.assertTrue(job.log_path.exists())

    def test_the_web_uis_rules(self):
        with self.assertRaisesRegex(HarnessError, "faketandem runs on the simulator"):
            jobrun._start_job({"pump": "faketandem"}, "rooted-vnc")
        with self.assertRaisesRegex(HarnessError, "app must be trio or loop"):
            jobrun._start_job({"app": "example"}, "simulator")
        with self.assertRaisesRegex(HarnessError, "agent_minutes"):
            jobrun._start_job({"agent_minutes": "500"}, "simulator")
        with mock.patch.object(webui, "_xcodes", return_value=[]):
            with self.assertRaisesRegex(HarnessError, "Xcode_26.2.app is not installed"):
                jobrun._start_job({"xcode": "26.2"}, "simulator")
        self.assertFalse(webui.JOBS_DIR.exists() and any(webui.JOBS_DIR.iterdir()))

    def test_ci_inputs_rules(self):
        with self.assertRaisesRegex(HarnessError, "bare number is ambiguous"):
            jobrun._start_job({"submodules": "12"}, "simulator")

    def test_web_ui_leaves_a_live_job_run_alone(self):
        for command, alive in (("/x/.venv/bin/python -m harness.cli job run -f trio=dev", True),
                               ("/x/.venv/bin/python -m harness.cli webui", True),
                               ("/x/.venv/bin/python -m harness.cli shot", False)):
            with mock.patch.object(webui.subprocess, "run", return_value=Namespace(stdout=command + "\n")):
                self.assertEqual(webui._server_alive(os.getpid() + 1), alive, command)


def fake_job(tmp: Path, stages: dict, log: str = "", status: str = "running", post_comment=False, comment=None):
    d = tmp / "webui" / "20261129-120000"
    d.mkdir(parents=True, exist_ok=True)
    (d / "log.txt").write_text(log)
    return webui.Job(d, {"status": status, "stages": stages, "comment": comment,
                         "inputs": {"app": "trio", "post_comment": post_comment}})


class Steps(JobsDir):
    def names(self, steps):
        return [(s["name"], s["status"], s["conclusion"]) for s in steps]

    def test_queued(self):
        self.assertEqual(self.names(jobrun.steps(fake_job(self.tmp, {}))), [
            ("Build, install, launch, smoke (trio-test-e2e)", "queued", None),
            ("Agent (Claude Code tests what the PR describes)", "queued", None),
            ("Highlights (a separate Claude pass picks the relevant screenshots)", "queued", None),
        ])

    def test_e2e_running_with_its_stages(self):
        job = fake_job(self.tmp, {"e2e": {"status": "running"}},
                       "== stage: checkout (Trio)\nnoise\n== stage: build (Trio)\n")
        self.assertEqual(self.names(jobrun.steps(job))[:3], [
            ("Build, install, launch, smoke (trio-test-e2e)", "in_progress", None),
            ("trio-test-e2e: checkout", "completed", "success"),
            ("trio-test-e2e: build", "in_progress", None),
        ])

    def test_ended(self):
        job = fake_job(self.tmp, {"e2e": {"status": "passed"}, "agent": {"status": "failed"},
                                  "highlights": {"status": "skipped"}},
                       "== stage: checkout (Trio)\n== stage: report\n", status="failed")
        self.assertEqual(self.names(jobrun.steps(job, ended=True)), [
            ("Build, install, launch, smoke (trio-test-e2e)", "completed", "success"),
            ("trio-test-e2e: checkout", "completed", "success"),
            ("trio-test-e2e: report", "completed", "success"),
            ("Agent (Claude Code tests what the PR describes)", "completed", "failure"),
            ("Highlights (a separate Claude pass picks the relevant screenshots)", "completed", "skipped"),
        ])

    def test_e2e_failed_and_the_rest_never_reached(self):
        job = fake_job(self.tmp, {"e2e": {"status": "failed"}}, "== stage: checkout (Trio)\n== stage: build\n",
                       status="failed")
        self.assertEqual(self.names(jobrun.steps(job, ended=True)), [
            ("Build, install, launch, smoke (trio-test-e2e)", "completed", "failure"),
            ("trio-test-e2e: checkout", "completed", "success"),
            ("trio-test-e2e: build", "completed", "failure"),
            ("Agent (Claude Code tests what the PR describes)", "completed", "skipped"),
            ("Highlights (a separate Claude pass picks the relevant screenshots)", "completed", "skipped"),
        ])

    def test_cancelled(self):
        job = fake_job(self.tmp, {"e2e": {"status": "passed"}, "agent": {"status": "failed"}}, status="cancelled")
        self.assertEqual([s["conclusion"] for s in jobrun.steps(job, ended=True)],
                         ["success", "cancelled", "cancelled"])

    def test_pr_comment_when_asked(self):
        job = fake_job(self.tmp, {}, post_comment=True, comment={"status": "posted"})
        self.assertEqual(self.names(jobrun.steps(job))[-1], ("PR comment", "completed", "success"))
        job = fake_job(self.tmp, {}, post_comment=True)
        self.assertEqual(self.names(jobrun.steps(job))[-1], ("PR comment", "queued", None))
        self.assertNotIn("PR comment", [s["name"] for s in jobrun.steps(fake_job(self.tmp, {}))])

    def test_steps_json_shape(self):
        self.out.mkdir()
        jobrun.write_steps(self.out, fake_job(self.tmp, {"e2e": {"status": "running"}}))
        data = json.loads((self.out / "steps.json").read_text())
        self.assertEqual(list(data), ["steps"])
        for step in data["steps"]:
            self.assertEqual(set(step), {"name", "status", "conclusion"})
            self.assertIn(step["status"], ("queued", "in_progress", "completed"))
            self.assertIn(step["conclusion"], (None, "success", "failure", "skipped", "cancelled"))
        self.assertFalse((self.out / "steps.json.tmp").exists())


class Running(JobsDir):
    FIELDS = {"submodules": "example-org/ExampleKit#12", "agent_minutes": "15"}

    def go(self, fake_run_job, fields=None, output=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(webui.Manager, "_wait_for_others", lambda job: None), \
                mock.patch.object(webui, "run_job", fake_run_job), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = jobrun.run(fields or self.FIELDS, "simulator", self.out if output else None)
        return rc, stdout.getvalue(), stderr.getvalue()

    def passing(self, rd):
        def run_job(job):
            job.stage("e2e", "running")
            with open(job.log_path, "a") as fh:
                fh.write("== stage: checkout (Trio)\n== stage: report\n")
            job.update(run_dir=str(rd))
            job.stage("e2e", "passed")
            job.stage("agent", "running")
            job.stage("agent", "passed")
            job.stage("highlights", "running")
            job.stage("highlights", "passed")
            job.update(status="passed")
        return run_job

    def test_passed_writes_what_ci_uploads(self):
        rd = self.make_run_dir()
        os.symlink(rd / "report.html", rd / "linked.html")
        os.symlink(self.tmp / "nowhere", rd / "dangling")
        rc, out, err = self.go(self.passing(rd))
        self.assertEqual(rc, 0, err)
        self.assertIn(f"run: {rd}\n", out)
        names = sorted(p.name for p in self.out.iterdir())
        self.assertEqual(len(names), 4, names)
        copy = next(n for n in names if n.startswith("trio-e2e-"))
        self.assertRegex(copy, r"^[a-z0-9][a-z0-9_-]*-e2e-[0-9]+$")
        self.assertEqual(sorted(set(names) - {copy}), ["comment.md", "report.html", "steps.json"])
        run_copy = self.out / copy
        self.assertEqual(json.loads((run_copy / "run.json").read_text())["status"], "passed")
        self.assertTrue((run_copy / "screenshots" / "001.png").is_file())
        self.assertTrue((run_copy / "comment.md").is_file())       # written into the run first, as in CI
        self.assertFalse((run_copy / ".hidden").exists())
        self.assertFalse((run_copy / "dangling").exists())
        self.assertFalse((run_copy / "linked.html").is_symlink())
        self.assertEqual((run_copy / "linked.html").read_text(), "<html>invented report</html>")
        for p in run_copy.rglob("*"):
            self.assertFalse(p.is_symlink(), p)
        self.assertEqual((self.out / "report.html").read_text(), "<html>invented report</html>")
        self.assertIn("Invented summary", (self.out / "comment.md").read_text())
        steps = json.loads((self.out / "steps.json").read_text())["steps"]
        self.assertTrue(all(s["status"] == "completed" for s in steps), steps)
        self.assertEqual([s["conclusion"] for s in steps], ["success"] * len(steps))
        self.assertIn("artifact: ", out)

    def test_digits_of_the_job_id(self):
        self.assertEqual(jobrun.job_digits("20261129-173210"), "20261129173210")
        self.assertEqual(jobrun.job_digits("20261129-173210x"), "20261129173210")

    def test_a_comment_the_run_has_is_kept(self):
        rd = self.make_run_dir()
        (rd / "comment.md").write_text("posted earlier")
        self.assertEqual(self.go(self.passing(rd))[0], 0)
        self.assertEqual((self.out / "comment.md").read_text(), "posted earlier")

    def test_failed(self):
        rd = self.make_run_dir()

        def run_job(job):
            job.update(run_dir=str(rd))
            job.stage("e2e", "failed")
            job.update(status="failed")
        rc, _, err = self.go(run_job)
        self.assertEqual(rc, 1)
        self.assertIn("the job ended failed", err)
        self.assertTrue((self.out / "report.html").exists())

    def test_an_error_in_the_job(self):
        def run_job(job):
            raise RuntimeError("invented trouble")
        rc, _, err = self.go(run_job)
        self.assertEqual(rc, 1)
        self.assertIn("invented trouble", err)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["steps.json"])   # no run: nothing else

    def test_no_output(self):
        rd = self.make_run_dir()
        rc, out, _ = self.go(self.passing(rd), output=False)
        self.assertEqual(rc, 0)
        self.assertFalse(self.out.exists())

    def test_sigterm_cancels(self):
        rd = self.make_run_dir()
        cancelled_seen = threading.Event()

        def run_job(job):
            job.update(run_dir=str(rd))
            job.stage("e2e", "running")
            os.kill(os.getpid(), signal.SIGTERM)       # as osaid-review's cancel does, to the process group
            deadline = time.monotonic() + 10
            while not job.cancelled and time.monotonic() < deadline:
                time.sleep(0.05)
            if job.cancelled:
                cancelled_seen.set()
        previous = signal.getsignal(signal.SIGTERM)
        rc, _, err = self.go(run_job)
        self.assertTrue(cancelled_seen.is_set())
        self.assertEqual(rc, 1)
        self.assertIn("ended cancelled", err)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)       # put back
        steps = json.loads((self.out / "steps.json").read_text())["steps"]
        self.assertEqual(steps[0], {"name": "Build, install, launch, smoke (trio-test-e2e)", "status": "completed",
                                    "conclusion": "cancelled"})
        self.assertTrue(all(s["status"] == "completed" for s in steps))
        self.assertTrue((self.out / "report.html").exists())       # as far as the run got


class Command(JobsDir):
    def test_refused_under_a_jobs_agent(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"TH_JOB_AGENT": "1"}), contextlib.redirect_stderr(stderr), \
                mock.patch.object(jobrun, "run") as run:
            with self.assertRaises(SystemExit) as caught:
                cli.main(["job", "run", "-f", "trio=dev"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("refused", stderr.getvalue())
        run.assert_not_called()

    def test_cli(self):
        with mock.patch.object(jobrun, "run", return_value=0) as run, mock.patch.dict(os.environ, {"TH_JOB_AGENT": ""}):
            self.assertEqual(cli.main(["job", "run", "-f", "app=loop", "-f", "pump=pod-dash", "--target", "sim",
                                       "--output", str(self.out)]), 0)
        run.assert_called_once_with({"app": "loop", "pump": "pod-dash"}, "simulator", self.out)

    def test_bad_input_is_an_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), mock.patch.dict(os.environ, {"TH_JOB_AGENT": ""}):
            self.assertEqual(cli.main(["job", "run", "-f", "bogus=1"]), 2)
        self.assertIn("bogus: not an input", stderr.getvalue())

    def test_a_failed_run_exits_nonzero(self):
        with mock.patch.object(jobrun, "run", return_value=1), mock.patch.dict(os.environ, {"TH_JOB_AGENT": ""}):
            self.assertEqual(cli.main(["job", "run"]), 1)


if __name__ == "__main__":
    unittest.main()
