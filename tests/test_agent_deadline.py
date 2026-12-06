"""A job agent's time: the hook that tells it, after every tool call past its deadline, to wrap up
(ci/agent-deadline.py, registered by ci/claude-sandbox.py), the jobs that set the deadline and the hard stop
(e2e.yml, harness/webui.py), and the prompts that say how long the agent has."""
import importlib.util
import json
import os
import re
import shlex
import subprocess
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ci(name: str):
    spec = importlib.util.spec_from_file_location("ci_" + name.replace("-", "_"), REPO_ROOT / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = _ci("agent-deadline")
SANDBOX = _ci("claude-sandbox")
JOB = (REPO_ROOT / ".github" / "workflows" / "e2e.yml").read_text()


def run_hook(settings: dict, event: str, env: dict) -> str:
    """The hook as Claude Code runs it: the settings' command, the event's JSON on stdin, Claude Code's environment."""
    (entry,) = settings["hooks"][event]
    (hook,) = entry["hooks"]
    base = {k: v for k, v in os.environ.items() if not k.startswith("TH_AGENT_")}
    stdin = json.dumps({"hook_event_name": event, "tool_name": "Bash", "tool_input": {"command": "./trio-test-harness shot"}})
    p = subprocess.run(shlex.split(hook["command"]), input=stdin, capture_output=True, text=True,
                       env={**base, **env}, timeout=hook["timeout"])
    assert p.returncode == 0, p.stderr
    return p.stdout


class Note(unittest.TestCase):
    def test_nothing_before_the_deadline(self):
        self.assertIsNone(D.note(now=99, deadline=100, stop=400))

    def test_after_it_the_time_over_and_the_time_left(self):
        text = D.note(now=165, deadline=100, stop=400)
        self.assertIn("TIME IS UP", text)
        self.assertIn("ended 1:05 ago", text)
        self.assertIn("stopped in 3:55", text)
        self.assertIn("final answer", text)

    def test_never_a_negative_time_left(self):
        self.assertIn("stopped in 0:00", D.note(now=500, deadline=100, stop=400))


class Hook(unittest.TestCase):
    settings = SANDBOX.settings("sim")

    def test_registered_after_every_tool_call_failed_ones_too(self):
        for event in ("PostToolUse", "PostToolUseFailure"):
            (entry,) = self.settings["hooks"][event]
            self.assertEqual(entry["matcher"], "*")
            self.assertIn("agent-deadline.py", entry["hooks"][0]["command"])

    def test_silent_with_no_deadline_and_before_it(self):
        self.assertEqual(run_hook(self.settings, "PostToolUse", {}), "")
        later = time.time() + 600
        self.assertEqual(run_hook(self.settings, "PostToolUse",
                                  {"TH_AGENT_DEADLINE": f"{later:.0f}", "TH_AGENT_STOP": f"{later + 300:.0f}"}), "")

    def test_past_the_deadline_it_adds_the_note_for_the_event_it_answers(self):
        past = time.time() - 30
        for event in ("PostToolUse", "PostToolUseFailure"):
            out = json.loads(run_hook(self.settings, event,
                                      {"TH_AGENT_DEADLINE": f"{past:.0f}", "TH_AGENT_STOP": f"{past + 300:.0f}"}))
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], event)
            self.assertIn("TIME IS UP", out["hookSpecificOutput"]["additionalContext"])

    def test_a_malformed_deadline_is_ignored(self):
        self.assertEqual(run_hook(self.settings, "PostToolUse", {"TH_AGENT_DEADLINE": "soon"}), "")


class Prompts(unittest.TestCase):
    def test_every_agent_prompt_says_how_long_the_agent_has(self):
        prompts = sorted((REPO_ROOT / "ci").glob("agent-prompt*.md"))
        self.assertEqual(len(prompts), 4)
        for p in prompts:
            text = p.read_text().format(run_dir="runs/x", smoke_note="", extra="", minutes=30)
            self.assertIn("You have 30 minutes.", text, p.name)

    def test_both_callers_give_the_minutes(self):
        self.assertIn('minutes=os.environ["IN_AGENT_MINUTES"]', JOB)
        self.assertIn('minutes=inp["agent_minutes"]', (REPO_ROOT / "harness" / "webui.py").read_text())

    def test_the_limits_explain_the_wrap_up(self):
        for name in ("agent-limits.md", "agent-limits-rooted-vnc.md"):
            self.assertIn('"TIME IS UP"', (REPO_ROOT / "ci" / name).read_text(), name)


class Jobs(unittest.TestCase):
    def test_ci_and_the_web_ui_give_the_same_wrap_up_time(self):
        from harness import webui
        (grace,) = re.findall(r"^      AGENT_GRACE_MINUTES: (\d+)$", JOB, re.M)
        self.assertEqual(int(grace), webui.AGENT_GRACE_MINUTES)
        self.assertGreater(webui.AGENT_GRACE_MINUTES, 0)

    def test_ci_sets_the_deadline_stops_at_the_hard_stop_and_its_step_outlasts_it(self):
        self.assertIn("TH_JOB_AGENT=1 TH_AGENT_DEADLINE=$deadline TH_AGENT_STOP=$stop", JOB)
        self.assertIn("""perl -e 'alarm shift; exec @ARGV or die "exec: $!"' "$(( stop - start ))\"""", JOB)
        self.assertIn("rounds * (IN_AGENT_MINUTES + AGENT_GRACE_MINUTES)", JOB)

    def test_the_web_ui_sets_the_deadline_and_stops_at_the_hard_stop(self):
        src = (REPO_ROOT / "harness" / "webui.py").read_text()
        self.assertIn('"TH_AGENT_DEADLINE": f"{deadline:.0f}", "TH_AGENT_STOP": f"{stop:.0f}"', src)
        self.assertIn("timeout=stop - time.time()", src)


if __name__ == "__main__":
    unittest.main()
