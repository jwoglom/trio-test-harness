"""The Claude model IDs known to the harness, and the thinking levels a job's agent can run with. The model is a free
text field everywhere (web UI, `job run`, trio-test-ci, the workflows): these are its reference list, not a limit, and an
alias (`sonnet`, `opus`) still works, meaning whatever the machine's Claude Code says it means.

IDs: https://platform.claude.com/docs/en/about-claude/models/overview and .../model-deprecations (the active ones;
Mythos is for verified organizations only); effort levels: .../build-with-claude/effort. Checked 2026-12-29. Claude Code
runs a level a model lacks as the highest it has below it. The 5.6 models need Claude Code 2.1.354 or later.
Adding one: add it here, run `python3 ci/workflows.py`, then copy the list into e2e.yml and webui.html
(tests/test_workflows.py fails until they match).
"""
from __future__ import annotations

# the default first
MODELS = ("claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2", "claude-haiku-5-5",
          "claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6",
          "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
          "claude-fable-5-1", "claude-fable-5", "claude-haiku-4-5-20251001",
          "claude-mythos-5-2", "claude-mythos-5-1", "claude-mythos-5")
DEFAULT_MODEL = MODELS[0]
# the small classifier calls (harness/watchscope.py, scenarioscope.py); TH_SCOPE_MODEL overrides it
SCOPE_MODEL = "claude-haiku-5-5"
EFFORTS = ("medium", "high", "xhigh")   # claude --effort; "default" or blank: no flag, Claude Code's own
