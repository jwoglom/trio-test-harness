"""A Claude Code hook for a job's agent: once its time is up, every tool result says so, until the session ends.

    TH_AGENT_DEADLINE=<epoch s> TH_AGENT_STOP=<epoch s> claude -p ...   # ci/claude-sandbox.py registers the hook

A job gives each agent pass agent_minutes (the deadline) and stops the session a few minutes later (the hard stop:
.github/workflows/e2e.yml, harness/webui.py). A session stopped there leaves no final answer, so the run has no
findings. In the minutes between, this hook tells the agent after every tool call (PostToolUse, PostToolUseFailure)
that time is up and how long it has left, so that it stops testing and writes its summary. Before the deadline, or
with no deadline set (the highlights pass, a resumed conversation), it adds nothing. `th wait` keeps to the same
deadline (harness/cli.py), so that a long wait does not use up the wrap-up time.
"""
from __future__ import annotations

import json
import os
import sys
import time


def mmss(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def note(now: float, deadline: float, stop: float) -> str | None:
    """What the agent is told after a tool call at `now`; None before the deadline."""
    if now < deadline:
        return None
    return (f"TIME IS UP. This test pass's time ended {mmss(now - deadline)} ago, and the session will be stopped in "
            f"{mmss(stop - now)}, finished or not. A stopped session loses its final answer, and the run then has no "
            "findings. Stop testing now: start no new check and no wait. If a setting you changed is still changed and "
            "a step or two puts it back, do that. Record anything left undone with `./trio-test-harness run note "
            "\"...\"`. Then give your final answer: the verdict and findings, and what you did not get to test.")


def main() -> int:
    try:
        deadline = float(os.environ["TH_AGENT_DEADLINE"])
        stop = float(os.environ.get("TH_AGENT_STOP") or deadline)
    except (KeyError, ValueError):
        return 0
    try:
        event = json.load(sys.stdin).get("hook_event_name") or "PostToolUse"
    except (ValueError, AttributeError):
        event = "PostToolUse"
    text = note(time.time(), deadline, stop)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
